# Consensus FASTA (`.cfa` / `.bfa`)

The `.cfa` (**consensus FASTA**) format is a coordinate-preserving
multi-FASTA standard in the **RAW** category for exchanging quality-processed
30x WGS diploid genotype calls — serving the same simple, self-contained role
for whole-genome sequencing that consumer microarray RAW files serve for SNP
chips. The companion `.bfa` (**binary consensus FASTA**) format provides an
8-bit binary encoding for internal representations, machine-to-machine piping,
and fast vectorized comparisons.

## Commands

```bash
# Convert a gVCF (or VCF) to a bgzipped, faidx-indexed consensus FASTA .cfa.gz
wgsextract consensus cfasta --input sample.g.vcf.gz --ref hs38.fa.gz

# Write a binary consensus FASTA (.bfa) with embedded contig index
wgsextract consensus cfasta --input sample.g.vcf.gz --ref hs38.fa.gz --binary

# Apply depth/GQ thresholds before stripping quality fields
wgsextract consensus cfasta --input sample.g.vcf.gz --ref hs38.fa.gz --min-dp 10 --min-gq 20

# Reconstruct a standard bgzipped, tabix-indexed gVCF from a .cfa / .cfa.gz / .bfa
wgsextract consensus to-gvcf --input sample.cfa.gz --ref hs38.fa.gz

# Emit haploid genotypes (0/1/.) on haploid contigs when converting back
wgsextract consensus to-gvcf --input sample.cfa.gz --ref hs38.fa.gz --haploid-contigs chrY,chrM

# Compare any two files (cFASTA vs cFASTA, cFASTA vs RAW, or RAW vs RAW)
wgsextract consensus compare --input person1.cfa.gz --input2 person2.cfa.gz --min-cm 1.0
```

`consensus cfasta` also takes a BAM/CRAM: it first calls the sample's gVCF into
the output folder, then converts that, in one run.

In the desktop app, **Tasks: Generate cFASTA** makes a `.cfa` from a BAM/CRAM
or a gVCF. **RAW: Compare two files** accepts any combination of RAW or cFASTA
files: two cFASTAs generate GEDMatch-style shared segment matches (>= 1 cM) with
a chromosome comparison graphic, table, and downloadable `.csv`; unlike files
convert the cFASTA to the same microarray form and run a microarray comparison.

## Encoding table

| Code | Standard IUPAC | `.cfa` diploid meaning | Unordered alleles | `.bfa` 8-bit encoding |
|---|---|---|---|---|
| `A`, `C`, `G`, `T` | Concrete base | Homozygous (or haploid) base | `AA`, `CC`, `GG`, `TT` | `x000 00 00`, `x000 01 01`, `x000 10 10`, `x000 11 11` |
| `R`, `Y`, `S`, `W`, `K`, `M` | 2-base ambiguity | Heterozygous SNV | `AG`, `CT`, `CG`, `AT`, `GT`, `AC` | `x000 00 10`, `x000 01 11`, `x000 01 10`, `x000 00 11`, `x000 10 11`, `x000 00 01` |
| `B`, `D`, `H`, `V` | 3-base ("not A/C/G/T") | Heterozygous deletion + base | `-A`, `-C`, `-G`, `-T` | `x010 00 --`, `x010 01 --`, `x010 10 --`, `x010 11 --` |
| `-` | Gap | Homozygous deletion (1 bp per `-`) | `--` | `0011 ----` (`0x30`) |
| `=` | Lowercase gap | Homozygous deletion + trailing insertion | `--` (lowercase `-`) | `1011 ----` (`0xB0`) |
| `N` | Any base | Unread / undetermined position in the sample | `NN` | `x001 ----` (`0x10`) |
| `I`, `E`, `L` | Extended (microarray) | Microarray `II`, `DD`, `DI` indel calls | `II`, `DD`, `DI` | `x100 ----`, `x110 ----`, `x101 ----` |

In `.bfa` 8-bit bytes:
- Bit 7 (`0x80`): case / insertion anchor (`0` = upper, `1` = lower; `=` has bit 7 = `1`)
- Bit 6 (`0x40`): IEL microarray indel flag (`0` = normal, `1` = I/E/L)
- Bits 5–4 (`0x30`): `00` = normal (`I` if IEL), `01` = `N` (`L` if IEL), `10` = single delete `B/D/H/V` (`E` if IEL), `11` = double delete `-` / `=`
- Bits 3–2 (`0x0C`) and bits 1–0 (`0x03`): 2-bit bases (`00`=A, `01`=C, `10`=G, `11`=T) with lower value on the left.

### Coordinate preservation & insertion contigs

- Every reference chromosome keeps **exact 1:1 coordinate length** with the
  reference genome (`len(seq) == LN`). Deletions never shift downstream
  coordinates.
- **Alphabetic case (and `=` for `-`) changes only to signal insertions:**
  lowercasing the 1-based anchor base immediately before the insertion
  (`a, c, g, t, r, y, s, w, k, m, b, d, h, v, =`) indicates that inserted
  bases live in a trailing insertion contig appended after all reference contigs:
  - Header: `><chrom>_<pos> [LN=<len>] [anchor=<chrom>:<pos>]`
  - Homozygous insertion (e.g. `C -> CGG`, `1/1`): main seq has `c`; contig has `GG`.
  - Heterozygous insertion (e.g. `C -> CTT`, `0/1`): main seq has `c`; contig has `VV` (`-T, -T`).
  - Compound heterozygous insertion (e.g. `A -> AGG,AT`, `1/2`): main seq has `a`; contig has `KH` (`G/T`, `G/-`).
- Reference sequence headers use GenBank `[key=value]` modifiers:
  - Every reference contig: `><chrom> [LN=<length>] [M5=<md5>]`
  - First contig also includes `[name=<sample>] [assembly_date=<YYYY-MMM-DD>] [reference=<code>] [assembly_type=diploid] [organism=Homo sapiens] [format=wgse-consensus-fasta/1]`.
