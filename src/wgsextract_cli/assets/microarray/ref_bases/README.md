# Packaged Microarray Reference-Base Tables

Compact binary tables of uppercase forward-strand reference nucleotides
(`A`/`C`/`G`/`T`, 2 bits per site) at the union of all 57 consumer microarray
template bodies (both reference-library bootstrap and CLI-packaged templates,
with `corrections.tsv` applied).

Used offline by `wgsextract microarray identify --detailed` to compute fully-reference,
half-variant, and fully-variant percentages without requiring an 800 MB
reference genome FASTA. When a local indexed FASTA matching the file's build is
available (or passed via `--ref`), any site absent from these tables — or builds
without a packaged table, such as NCBI36 or T2T-CHM13 — falls back to reading
the FASTA via `samtools faidx`.

## Assets

| File | Build | MT | Sites | Bytes (gz) | SHA-256 |
|---|---|---|---:|---:|---|
| `grch37.bin.gz` | GRCh37 (`hs37d5.fa.gz`) | rCRS (16,569 bp) | 2,319,655 | 4,342,757 | `2847f50a9cb0092bdef49f70bc91b95d4571b84c0db6da198ca1c78d8bf8dda2` |
| `grch38.bin.gz` | GRCh38 (`hg38.fa.gz`) | rCRS (16,569 bp) | 2,317,914 | 4,339,595 | `59b0106f32ddc361d1c3e24a9558e33ae20a664fe36ec4cf71e8380a95dabee7` |

Only public reference-genome nucleotides at public marker coordinates are
stored; no genotypes, sample data, or vendor probe definitions are included.
Credit 1000 Genomes/IGSR for hs37d5 and UCSC for hg38. Those assembly terms
do not establish rights for the selection of coordinates from the vendor
templates or the separate UCSC liftOver inputs. See the `wheel/microarray-ref-bases`
entries in `assets/resource_terms/rights.json` for the known gaps.

## Rebuild

```sh
pixi run python scripts/build_microarray_ref_bases.py \
  --templates /path/to/reference/microarray/raw_file_templates \
  --grch37-fasta /path/to/hs37d5.fa.gz \
  --grch38-fasta /path/to/hg38.fa.gz \
  --hg38-to-hg19 /path/to/hg38ToHg19.over.chain.gz \
  --hg19-to-hg38 /path/to/hg19ToHg38.over.chain.gz
```
