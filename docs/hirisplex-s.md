# Export genotypes for the HIrisPlex-S calculator

`wgsextract extract hirisplex-s` writes a CSV for the [third-party HIrisPlex-S
calculator](https://hirisplex.erasmusmc.nl/), run by Erasmus MC. **WGS Extract
makes no eye, hair or skin colour prediction. It sends nothing and does not
open the website.** If you choose to open the website and upload the CSV,
you send the genotypes in the file to Erasmus MC. Read their terms before
uploading. The CSV has no personal name or path inside; it uses the same
`sample` identifier for everyone. The filename may still identify the sample,
so rename the file before sharing it if needed. Share only the CSV, not the
local result manifest.

```sh
wgsextract extract hirisplex-s --input sample.vcf.gz
wgsextract extract hirisplex-s --input sample.cram --ref GRCh38.fa --outdir export
wgsextract extract hirisplex-s --input microarray.txt.gz --build GRCh37
```

The export reads one local BAM or CRAM (with its index and matching indexed
reference FASTA), VCF/BCF (select a sample with `--sample` for a multi-sample
file), indexed [diploid FASTA](diploid-consensus-fasta.md) (`.dfna`, or BGZF with
`.fai` and `.gzi`), or supported [microarray file](microarray.md) (plain text,
gzip, or ZIP). Coordinates are supported on GRCh37, GRCh38 and T2T CHM13 v2.0
primary autosomes, with or without the `chr` prefix. Use `--build` if the input
has no assembly metadata or its build could only be guessed. Microarray files
must match the marker's rsID and position; use files with forward-strand
genotypes or a recognised vendor-strand correction.

The file `<input>_hirisplex-s.csv` follows the [calculator's upload
template](https://hirisplex.erasmusmc.nl/examples/hirisplexs.csv): the header
contains `sampleid` and 41 marker columns, and the single data row contains
allele counts (`0`, `1`, `2`) or `NA`. The results list markers that are
missing/unusable and those with low coverage separately; both are `NA` in the
CSV. A BAM/CRAM or a VCF with sample depth at the site uses a default minimum
of 10 reads (`--min-dp` overrides it). A VCF record without depth, a microarray
file, or a diploid FASTA cannot be checked for low coverage. Only explicit
VCF genotypes are read: an absent marker is not inferred to be homozygous
reference, and gVCF blocks are not expanded. Filtered, ambiguous or
unsupported calls also become `NA`.

## Panel sources and allele orientation

- Walsh et al., [*Global skin colour prediction from DNA*](https://doi.org/10.1007/s00439-017-1808-5)
  (2017), Table 1, and Chaitanya et al., [*The HIrisPlex-S system for eye,
  hair and skin colour prediction from DNA*](https://doi.org/10.1016/j.fsigen.2018.04.004)
  (2018), Table 1, describe the marker set and assayed alleles.
- GRCh37 and GRCh38 sites use [dbSNP](https://www.ncbi.nlm.nih.gov/snp/)
  genomic placements (1-based), from RefSNP and
  [Ensembl's dbSNP mappings](https://rest.ensembl.org/documentation/info/variation_id).
  T2T CHM13 v2.0 positions are unique,
  same-strand primary chromosome mappings from UCSC's
  [hg38ToHs1 chain](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/liftOver/hg38ToHs1.over.chain.gz),
  with reference alleles checked against UCSC hs1 sequence. These coordinates
  are bundled; nothing is fetched at run time.
- The [Erasmus MC manual](https://hirisplex.erasmusmc.nl/pdf/hirisplex.erasmusmc.nl.pdf)
  and upload template specify what the calculator counts. The counted allele
  is not always the reference or alternate allele and may be named on the
  opposite strand. For example, forward `A` is counted for `rs12913832_T`,
  and forward `G` for `rs6119471_C`, as the manual's strand note explains.
- The panel has 40 SNPs plus the MC1R single-A insertion, `rs312262906`
  (N29insA, [merged into rs796296176](https://www.ncbi.nlm.nih.gov/snp/rs796296176)).
  The export uses sequence-defined evidence for that insertion. A generic
  microarray `I/D` genotype cannot identify which repeat allele was measured,
  so that marker is `NA` for microarray files.

The Python API is `api.extract.hirisplex_s`; the local server advertises it
as `extract/hirisplex-s`. Neither provides a prediction or an upload operation.
