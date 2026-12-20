# Haploid consensus FASTA (`.hfna`)

`consensus hfasta` produces a coordinate-preserving haploid consensus for one
reference contig: mtDNA (`--target mt`) or chrY (`--target y`). Inputs may be
BAM/CRAM alignments, gVCF/VCF/BCF variant calls, or diploid consensus FASTA
(`.dfna` / `.dfna.gz`). The library and desktop app identify these files as
**hFASTA**, with an icon paired with dFASTA.

## Generate and inspect

```bash
wgsextract consensus hfasta --input sample.g.vcf.gz --ref hs38.fa.gz --target mt
wgsextract consensus hfasta --input sample.bam --ref hs38.fa.gz --target y
wgsextract consensus hfasta --input sample.dfna.gz --target mt --no-compress
wgsextract inspect --input sample_chrM.hfna.gz --detailed
```

Results default to `WGSEv6/` beside the input. Use `--outdir` or `--output` to
choose another destination. Compressed output uses BGZF, not ordinary gzip,
and has `.fai` and `.gzi` indexes; plain `.hfna` has a `.fai` index. The commands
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

## Calling and compatibility

Diploid heterozygous calls are masked to `N` by default. `--het-policy alt`
selects an alternative allele instead; it does not retain two alleles. BED
masks can further mark positions unread for all inputs; depth and quality
thresholds also apply to BAM/CRAM and gVCF/VCF/BCF inputs, but not dFASTA inputs.
A haploid consensus is not a representation of mtDNA heteroplasmy or all
variation in a sample.

`consensus phase` also produces `.hfna.gz` files for maternal/paternal
haplotypes. Phased files declare `wgse-diploid-fasta/1` together with
`assembly_type=haploid`. They remain recognized as hFASTA; the strict
`wgse-haploid-fasta/1` insertion-alphabet check does not change their
dFASTA-alphabet encoding. See [diploid consensus FASTA](diploid-consensus-fasta.md)
for that encoding.
