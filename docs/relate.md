# Sex, relatedness and ancestry (`ancestry relate`)

`wgsextract ancestry relate` answers three questions with
[somalier](https://github.com/brentp/somalier) (Pedersen et al. 2020,
*Genome Medicine*):

- **Is this file really mine?** It infers the sex from chrX and chrY and checks
  it against the sex already recorded for the file.
- **Are these samples from relatives?** It estimates the relatedness of every pair
  of inputs: about 1 for the same person, 0.5 for parent and child or full
  siblings, 0.25 for second-degree relatives, ~0.125 for third-degree
  relatives (such as first cousins), and about 0 for unrelated people.
  somalier's ~17,800-SNP kinship estimate is reliable out to about
  **third-degree** relatives. For fourth-degree and more distant relatives,
  low scores can overlap those of unrelated pairs. A low score or an
  `unrelated` label does not rule out a distant relationship. For that
  question, look at shared segments: [`--segments`](#shared-segments-for-every-pair)
  lists them for each pair of VCF samples.
- **Which continental group?** It predicts one of the five 1000 Genomes
  superpopulations (AFR, AMR, EAS, EUR, SAS). This is a coarse continental
  estimate, not an ancestry breakdown.

```sh
pixi install -e somalier                 # once: the optional somalier tool
wgsextract data get somalier        # once: sites and 1000 Genomes sketches (~85 MB)
wgsextract ancestry relate me.cram
wgsextract ancestry relate child.cram mother.cram father.cram --ped trio.ped
wgsextract ancestry relate me.cram somalier/cousin.somalier
wgsextract ancestry relate a.vcf.gz b.vcf.gz c.vcf.gz --segments --segment-sites panel.vcf.gz
```

## Inputs

BAM, CRAM and VCF files, and `.somalier` sketches from an earlier run. Each
BAM, CRAM or VCF is sketched at about 17,800 common SNPs (a few seconds for a
VCF, a few minutes for a 30x CRAM). The reference is found from the file's
header, as for other commands, or given with `--ref`. The sketches are kept in
`<outdir>/somalier/`: they are a few hundred kilobytes, so a relative can send
theirs instead of a whole genome.

somalier picks the sites file that matches each input's build and contig
names (GRCh38, GRCh37 and T2T-CHM13). Samples on different builds can be
compared. `--sites` uses your own sites VCF instead, for example for an
exome.

A BAM or CRAM gives the most accurate results. A VCF's genotypes are used
as called (REF and the site's ALT only; filtered, missing or other-allele
calls are unknown). A VCF lists only variants, so a site it lacks is usually
homozygous reference, but only in a whole-genome call set:

- For a sample of a **whole-genome, variants-only** VCF (single-sample or
  joint-called), missing autosomal sites are written into its sketch as
  homozygous reference. Such a sketch can be reused, or compared with BAMs,
  without changing the result. "Whole genome" means non-reference calls on at
  least 95% of the autosomes, at least 80% of the variant sites the sites'
  allele frequencies predict, and at least 400 records per autosomal megabase
  in the whole file. Whole-genome VCFs reach 89-100% of the sites (GIAB
  HG002/HG003/HG004 v4.2.1 98%, 1000 Genomes NA19240 89% and HG00513 92%);
  HG002's chromosomes 1-6 alone reach 38% and its chr20 3%. somalier's sites
  suit exomes, so HG002 in the xGen exome (+-100 bp) still reaches 90%; its
  25 records per megabase, against 1,408 for the whole VCF, tell it apart.
- For any other variants-only VCF (one chromosome, an exome or panel),
  missing sites stay unknown. The sample's relatedness then rests on its
  variant sites alone, so its pairs are reported as `uncertain`, with a
  `vcf_called_sites_only` warning.
- An all-sites VCF writes its hom-ref calls out, so they are used as they
  are, and its missing sites stay unknown, as a BAM's uncovered sites do;
  no warning.

chrX and chrY are never filled, so the sex reads only real calls. gVCFs are
refused: their no-call blocks can't be told from reference blocks.

Sample names come from the read group (SM; else the file name) or the VCF
header, and for a sketch from the name stored inside it, so a renamed
`.somalier` file still matches its pedigree row. A BAM/CRAM of several
samples, and names with path separators, are refused. When a BAM, CRAM or VCF
has the sample name of another input, it is prefixed with its file name.

## Outputs

In `--outdir`, else beside the first input (for sketches in an earlier run's
`somalier/` folder, in that run's folder):

| File | Contents |
| :--- | :--- |
| `relate.samples.tsv` | One row per sample: inferred sex and its confidence, the sex recorded before, the superpopulation and its probability, depths and chrX heterozygosity |
| `relate.pairs.tsv` | One row per pair: relatedness, likely relationship, IBS0/IBS2, sites shared, expected relatedness from `--ped`, and whether it is flagged |
| `segments_*/` | With `--segments`: one folder per compared pair (see below) |
| `relate.html`, `relate.ancestry.html` | somalier's interactive reports |
| `somalier/<sample>.somalier` | The sketches |
| `relate.manifest.json` | The [result manifest](result-manifest.md) |

`--format parquet` writes the two tables as Parquet.

## Shared segments for every pair

`--segments` also runs the [`qc segments`](qc-segments.md) comparison on every
pair of samples, including the samples of a joint VCF. `--segment-sites` names
the local SNP panel to compare at. It has the same requirements as
`qc segments --sites`: autosomal SNPs on the samples' build. somalier's own
sites are far too sparse. The method, its limits and the linear cM estimate are
described in [Shared autosomal segments](qc-segments.md), and a pair gets the
same result from either command.

Each pair has its own folder, such as `segments_ab12cd34/01_mother_child/`,
with `segments.tsv`, `blocks.tsv.gz` and `summary.json`. A rerun makes a new
`segments_*` folder and points `relate.pairs.tsv` to it. That table gains these
columns:

| Column | Contents |
| :--- | :--- |
| `segments` | Number of shared segments kept |
| `segment_total_mb`, `segment_total_cm` | Their total length, in Mb and as a linear cM estimate |
| `largest_segment_cm` | The longest one, as a linear cM estimate |
| `segments_file` | The pair's `segments.tsv`, relative to the folder of `relate.pairs.tsv` |
| `segments_skipped` | Why the pair wasn't compared; the other segment columns are then empty |

The Result Card lists the compared pairs with a link to each file. The links
work while the card stays beside its results.

A pair is skipped, with a `segments_skipped` warning, when:

- either sample comes from a BAM, CRAM, consensus FASTA or `.somalier` sketch,
  which aren't compared by segments yet;
- either VCF is on another build than the panel, names its chromosomes
  differently, or lists only variants without passing the whole-genome checks;
- too few SNPs are called in both samples, or no block holds enough of them to
  show sharing, so that a report of no segments would be misleading.

| Flag | Default | Use |
| :--- | :--- | :--- |
| `--segment-min-cm` | none; segments of at least 6 Mb are kept | Keep segments by linear cM estimate instead |
| `--segment-block-size` | 100000 bases | Widen the blocks for a panel with less than about one SNP per kb |

For the other thresholds, run `qc segments` on the pair. The relatedness
estimate and the segments are separate results: neither changes the other.

Each sample's genotypes at the panel are read once, and not again for each
pair. They are kept in memory at one byte per site and sample. The number of
pairs grows with the square of the number of samples: 10 samples make 45 pairs
and 100 make 4,950. At a panel of 2.4 million sites, five whole-genome VCFs took
2.6 minutes and 3.8 GB of memory, against 1.2 minutes and 3.7 GB for two;
comparing a pair took about 0.15 seconds. Reading a joint VCF needs memory for all of its samples'
calls at the panel, so split a large one into one VCF per person, for example
with `bcftools +split`, keeping the reference calls.

## Warnings

| Code | Meaning |
| :--- | :--- |
| `sex_mismatch` | somalier's sex disagrees with the sex recorded for the file: your override, a sex detected earlier, or for a BAM its chrX/chrY read counts (a CRAM is compared only once `inspect` or another command has recorded its sex) |
| `vcf_called_sites_only` | A VCF sample isn't a whole-genome variant call set: its pairs are `uncertain` |
| `same_person` | Two inputs are the same person |
| `segments_skipped` | With `--segments`: some pairs weren't compared; the pairs table says why |
| `relationship_mismatch` | With `--ped`: a pair is more than 0.1 away from the relatedness the pedigree implies, for example a swapped file |
| `ped_sex_mismatch` | With `--ped`: a sample's sex disagrees with the pedigree |

`--ped` takes a PED or PLINK `.fam` file (family, sample, father, mother,
sex), tab- or space-separated, naming the samples as `ancestry relate` does.
Alternatively, repeat `--pedigree-record INPUT,FATHER,MOTHER,SEX` for each
known record. Positions are 1-based in the input list, with one sample per
file. Use `0` for an unknown parent or sex, `1` for male and `2` for female.
`--require-pair` requires at least two samples, which may be in one joint VCF.

The sex and superpopulation of each BAM or CRAM are recorded in its
[sample workspace](sample-workspace.md) as `somalier_sex` and
`superpopulation`.

## Resources and licences

`data get somalier` downloads, and checks against pinned SHA-256
digests:

- somalier's sites files (MIT), from the brentp/somalier release attachments;
- `ancestry-labels-1kg.tsv` (MIT), from the somalier repository;
- `1kg.somalier.tar.gz`, sketches of the 2,504 unrelated 1000 Genomes samples
  from the NYGC high-coverage data, from
  [Zenodo record 3479773](https://zenodo.org/records/3479773) (CC BY 4.0,
  Brent Pedersen).

They go in `<library>/somalier/`. Each sketch's SHA-256 is recorded when the
archive is unpacked and checked before every use (well under a second); `data remove somalier` removes them.
Ancestry runs when they are installed, unless `--sites` gives another panel
(`--no-ancestry` skips it).

## Platforms

somalier is built for Linux and macOS (x86-64 and ARM64) and is not available
on Windows; use WSL2 there.
