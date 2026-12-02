# Diploid Consensus FASTA (`.dfna`)

The `.dfna` (**diploid FASTA nucleic acid**) format is a coordinate-preserving
multi-FASTA standard in the **RAW** category for exchanging quality-processed
30x WGS diploid genotype calls — serving the same simple, self-contained role
for whole-genome sequencing that consumer microarray RAW files serve for SNP
chips.

## Commands

```bash
# Convert a gVCF (or VCF) to a bgzipped, faidx-indexed diploid consensus .dfna.gz
wgsextract raw to-fasta --input sample.g.vcf.gz --ref hs38.fa.gz

# Apply depth/GQ thresholds before stripping quality fields
wgsextract raw to-fasta --input sample.g.vcf.gz --ref hs38.fa.gz --min-dp 10 --min-gq 20

# Reconstruct a standard bgzipped, tabix-indexed gVCF from a .dfna / .dfna.gz
wgsextract raw from-fasta --input sample.dfna.gz --ref hs38.fa.gz

# Emit haploid genotypes (0/1/.) on haploid contigs when converting back
wgsextract raw from-fasta --input sample.dfna.gz --ref hs38.fa.gz --haploid-contigs chrY,chrM
```

`raw to-fasta` also takes a BAM/CRAM: it first calls the sample's gVCF into
the output folder (`bcftools.g.vcf.gz`, as `vcf call --reference-evidence
gvcf` writes it), then converts that, in one run.

```bash
wgsextract raw to-fasta --input sample.cram --ref hs38.fa.gz
```

In the desktop app, **Diploid Consensus FASTA (.dfna)** is on the page for the
file it starts from: **BAM / CRAM: Extract & Transform** (BAM/CRAM to .dfna),
**VCF / gVCF: Extract & Transform** (gVCF to .dfna) and **RAW: Extract &
Transform** (.dfna back to a gVCF, under **dFASTA to gVCF**).

## Encoding table

| Code | Standard IUPAC | `.dfna` diploid meaning | Unordered alleles |
|---|---|---|---|
| `A`, `C`, `G`, `T` | Concrete base | Homozygous (or haploid) base | `AA`, `CC`, `GG`, `TT` |
| `R`, `Y`, `S`, `W`, `K`, `M` | 2-base ambiguity | Heterozygous SNV | `AG`, `CT`, `CG`, `AT`, `GT`, `AC` |
| `B`, `D`, `H`, `V` | 3-base ("not A/C/G/T") | Heterozygous deletion + base | `-A`, `-C`, `-G`, `-T` |
| `-` | Gap | Homozygous deletion (1 bp per `-`) | `--` |
| `.` | Gap | Unread / no-call where reference is `A/C/G/T` | `..` |
| `N` | Any base | Unread position where the reference assembly is `N` | `NN` |
| `n` | (special) | Reference `N` with a WGS call deliberately suppressed (`--mask-ref-n`) | suppressed |

### Coordinate preservation & insertion contigs

- Every reference chromosome keeps **exact 1:1 coordinate length** with the
  reference genome (`len(seq) == LN`). Deletions never shift downstream
  coordinates.
- **Insertions** are signaled by **lowercasing** the 1-based anchor base
  immediately before the insertion (`a, c, g, t, r, y, s, w, k, m, b, d, h, v`)
  and storing the diploid inserted bases in a trailing insertion contig
  appended after all reference contigs:
  - Header: `><chrom>_<pos> [LN=<len>] [anchor=<chrom>:<pos>]`
  - Homozygous insertion (e.g. `C -> CGG`, `1/1`): main seq has `c`; contig has `GG`.
  - Heterozygous insertion (e.g. `C -> CTT`, `0/1`): main seq has `c`; contig has `VV` (`-T, -T`).
  - Compound heterozygous insertion (e.g. `A -> AGG,AT`, `1/2`): main seq has `a`; contig has `KH` (`G/T`, `G/-`).
- Reference sequence headers use GenBank `[key=value]` modifiers:
  - Every reference contig: `><chrom> [LN=<length>] [M5=<md5>]`
  - First contig also includes `[name=<sample>] [assembly_date=<YYYY-MMM-DD>] [reference=<code>] [assembly_type=diploid] [organism=Homo sapiens] [format=wgse-diploid-fasta/1]`.

## Comparison with `bcftools consensus --iupac-codes`

| Feature | `.dfna` standard (`wgsextract raw to-fasta`) | `bcftools consensus -I` (v1.25) |
|---|---|---|
| Homozygous & het SNVs / MNVs | `ACGT` + `RYSWKM` | Same (`ACGT` + `RYSWKM`) |
| Raw gVCF (`<NON_REF>` / `<*>`) | Supported natively (with `MIN_DP`/`GQ`) | Fails unless pre-trimmed with `bcftools view --trim-alt-alleles` |
| Homozygous deletions | `-` per base (1:1 reference coordinates) | Shifts coordinates by default; `--mark-del -` keeps length but merges hom & het deletions |
| Heterozygous deletions | Overloaded `B` (`-A`), `D` (`-C`), `H` (`-G`), `V` (`-T`) | Applied as homozygous (same `-` as hom-del); no het-del encoding |
| Spanning deletions (`*` + SNV) | Encoded accurately (e.g. `*,G` -> `H`) | Skips overlapping SNV record with warning, losing the non-deleted allele |
| Insertions | Lowercase anchor + diploid trailing `<chrom>_<pos>` contig | Applied in-situ (breaks coordinates, requires `.chain`); het insertions applied as homozygous |
| Compound het indels (`1/2`) | Both alleles preserved (e.g. `b` + `B`, or `KH`) | Drops shorter allele |
| Reference `N` vs unread `.` | Distinct: `N` for ref-`N` unread, `.` for non-`N` unread | `-a .` / `-M .` overwrite ref `N` with `.`; `--absent` is $O(n^2)$ on centromeres |
| Partial missing (`0/.`, `./1`) | Always homozygous unread (`.` or `N`) | Emits the single present allele as homozygous |
| Header provenance | `[LN=...] [M5=...] [name=...] [reference=...]` | Bare `><chrom>` |

### Notes for a future upstream `bcftools consensus` PR

Adding `.dfna` support natively to `bcftools consensus` (e.g. a `--diploid-fasta`
mode) would require five focused changes:

1. Accept gVCF `<NON_REF>` / `<*>` reference blocks (`END=`) directly without
   failing the REF length check or requiring `--trim-alt-alleles`.
2. Encode heterozygous deletions as `B/D/H/V` (`-A/-C/-G/-T`) instead of
   applying them as homozygous deletions, and resolve VCF 4.2 spanning `*`
   alleles at overlapping SNV positions.
3. Add coordinate-preserving insertion output: lowercase the anchor base in the
   primary contig and emit diploid trailing `<chrom>_<pos>` contigs (using
   `B/D/H/V` for heterozygous insertions) after all reference contigs.
4. Distinguish reference-assembly `N` from sample-unread `.` in linear time
   (fixing `--absent`'s quadratic scan and treating partial missing `0/.`, `./1`
   as unread `.`/`N`).
5. Emit `[LN=...] [M5=...]` and first-contig assembly metadata modifiers on
   `>` headers.
