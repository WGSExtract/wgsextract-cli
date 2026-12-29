# Haploid consensus FASTA (`.cfa`)

`consensus hfasta` produces a coordinate-preserving haploid consensus FASTA
(`.cfa` / `.cfa.gz`) for one reference contig: mtDNA (`--target mt`) or chrY
(`--target y`). Inputs may be BAM/CRAM alignments, gVCF/VCF/BCF variant calls,
or consensus FASTA (`.cfa` / `.cfa.gz`). All consensus FASTA outputs use the
`.cfa` / `.cfa.gz` extension; whether a file is diploid or haploid internally is
recorded in its header tags (`assembly_type=haploid` and
`format=wgse-haploid-fasta/1`).

## Generate and inspect

```bash
wgsextract consensus hfasta --input sample.g.vcf.gz --ref hs38.fa.gz --target mt
wgsextract consensus hfasta --input sample.bam --ref hs38.fa.gz --target y
wgsextract consensus hfasta --input sample.cfa.gz --target mt --no-compress
wgsextract inspect --input sample_chrM.cfa.gz --detailed
```

Results default to `WGSEv6/` beside the input. Use `--outdir` or `--output` to
choose another destination. Compressed output uses BGZF, not ordinary gzip,
and has `.fai` and `.gzi` indexes; plain `.cfa` has a `.fai` index. The commands
use local tools and references by default.

Fast inspection reads metadata and index readiness without computing base
counts on indexed files. `--detailed` streams the sequences to report lengths,
unread bases (`N`), callability and integrity issues. Add `--verify-md5 --ref`
with a reference path to check the reference sequence against header `M5` tags.
`M5` describes the reference, not the sample consensus.

## Coordinate-preserving encoding

The main contig has exactly one character per reference position. Deletions
and insertions do not shift downstream reference coordinates.

| Character | Meaning |
| --- | --- |
| `A`, `C`, `G`, `T` | Called haploid base |
| `-` | Deleted reference base |
| `N` | Unread or undetermined reference position |
| `a`, `c`, `g`, `t` | Called base with an insertion immediately after this position |

Inserted bases are stored separately as uppercase `ACGT`, without diploid
ambiguity codes, gaps or unread bases. For example, an insertion of `GG` after
reference position 2 is represented as:

```text
>chrM [LN=4] [format=wgse-haploid-fasta/1] [assembly_type=haploid] [target=chrM]
AcGT
>chrM_2 [LN=2] [anchor=chrM:2]
GG
```

The main sequence still has length 4. The insertion contig has length 2 and a
1-based anchor. Generated main-contig headers also carry reference `M5` and
sample/provenance metadata when available.

Detailed inspection checks the main sequence alphabet, insertion lengths and
anchor counts. For `wgse-haploid-fasta/1` files it also reports characters
other than uppercase `ACGT` in insertion contigs as integrity issues. An issue
is reported in the inspection result; inspection does not rewrite the file.

## Ploidy, PAR masking, and compatibility

- **chrY PAR masking:** Pseudoautosomal regions (PAR1 and PAR2) on chrY are
  always masked to `N` (and any insertions anchored inside them are dropped),
  whether or not the reference FASTA is PAR-masked (including T2T-CHM13v2.0).
  Human-scale chrY inputs with an unrecognized reference build are refused so
  PAR regions are never emitted unmasked.
- **chrM and chrY:** Always encoded as haploid in both `consensus hfasta`,
  `consensus cfasta`, and yFull Y+MT `.cfa.gz` exports.
- **chrX:** PAR1 and PAR2 are always diploid (for both male and female
  samples); non-PAR chrX is haploid for male samples when the reference build's
  PAR coordinates are known, and diploid for female or unknown-sex samples.
- **Heterozygous calls:** Diploid heterozygous calls on haploid targets are
  masked to `N` by default. `--het-policy alt` in `consensus hfasta` selects an
  alternative allele instead; it does not retain two alleles. BED masks can
  further mark positions unread for all inputs; depth and quality thresholds
  also apply to BAM/CRAM and gVCF/VCF/BCF inputs, but not `.cfa` inputs. A
  haploid consensus is not a representation of mtDNA heteroplasmy or all
  variation in a sample.

`consensus phase` also produces `.cfa.gz` files for maternal/paternal
haplotypes. Phased files declare `assembly_type=haploid` in their header. See
[consensus FASTA](consensus-fasta.md) for the full `.cfa` encoding.
