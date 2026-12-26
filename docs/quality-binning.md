# Quality-score binning

`wgsextract reads bin-quality` writes a new BAM, CRAM or FASTQ with fewer
base-quality values. This is **lossy**: the original scores cannot be recovered
from the output. Keep the lab originals if you may need to repeat an analysis
with full-resolution scores. Binning is never applied by another command.

Use it when storage matters more than retaining every quality value, particularly
for full-resolution MGI/DNBSEQ reads. Do not assume that variant calls or other
quality-dependent analyses will be identical. Qualify your own workflow before
replacing its working inputs; this command does not establish clinical accuracy.
See the [measured effect on variant calls](#measured-effect-on-variant-calls).

```sh
wgsextract reads bin-quality --input sample.bam
wgsextract reads bin-quality --input sample.cram --ref hs38.fa --scheme illumina8
wgsextract reads bin-quality --input sample_R1.fastq.gz --input-r2 sample_R2.fastq.gz
wgsextract reads bin-quality --input sample.bam --scheme rta3 --output sample_rta3.bam
wgsextract reads bin-quality --input sample.bam --bins "0-2=2,3-14=12,15-29=23,30-=37"
```

## What changes

Only QUAL changes. Read order, names, sequences, alignment fields and tag values stay
unchanged. Each `N` or `n` base keeps its original quality, including unusual
no-call values. Missing BAM/CRAM qualities remain missing, except for the
ambiguous single-base case described below. BAM and CRAM headers are retained, with an added `@PG` line recording the preset name (or `custom`)
and the exact resolved mapping. For CRAM, htslib updates `@SQ UR` to the chosen
local reference path if it differs from the original; `M5` and other header
fields remain unchanged.

Single-base BAM/CRAM records with SAM QUAL `*` are refused: SAM text cannot
distinguish a real Q9 from a missing quality, including at an N base. Custom
mappings that would write single-base Q9 are also refused. The check covers
the entire rewrite, so a record beyond the preflight sample still aborts
without publishing output. Keep the original alignment for these cases.

BAMs and CRAMs with float auxiliary tags (`f` or `B:f`), including minimap2's
`de:f` and PacBio's `rq:f`, use a binary rewrite that preserves auxiliary bytes
exactly. This needs the **optional pysam package on macOS/Linux**. Native Windows
and minimal installations without pysam still refuse these inputs, with no
published output. No dependency is installed automatically.

Inputs without float tags keep the faster samtools SAM-text path. A float tag
found after preflight restarts the rewrite from the original input using the
binary path; the partial text-path output is discarded. The binary path also
retains the single-base refusal above. Float tags are never rounded for output.

CRAM requires a **local reference FASTA** matching the input. The output retains
the input's CRAM version. BAM/CRAM use the existing samtools installation and
`--threads`; no tool, reference or other data is downloaded. FASTQ inputs must
use **Phred+33** qualities, have four lines per read and may be plain, gzip or BGZF.
Each input is sampled and checked separately, so one mate cannot hide another
mate's encoding. Once an input's sample contains at least 10,000 quality-bearing
bases, it is refused as possible Phred+64 only when the minimum quality byte is
at least ASCII 64
(`@`) and the maximum is above ASCII 75 (`K`) but at most ASCII 104 (`h`).
Phred+33 samples using only `@`–`J`, or containing values above `h`, are not
refused by this check. Smaller samples do not establish Phred+64 evidence.
Paired inputs must have matching read names and counts. FASTQ outputs are always BGZF-compressed,
including when an explicit output filename does not end in `.gz`. When `bgzip`
is available, FASTQ gzip/BGZF reading and BGZF writing share the `--threads`
budget; otherwise the built-in gzip/BGZF codecs are single-threaded.

## Check before and after

For background, see [Developing a Nucleotide Base Quality Metric from Sequencing
for Consumer WGS tests run in WGS Extract](https://docs.google.com/document/d/1mvbTcYK4UYsSUYaVCTB9jDuhlRZvT7UZsaaV9b67Rs0/edit?usp=share_link).
It compares consumer NovaSeq and MGI quality distributions and cites the
Illumina white paper below. Its stored-quality checks sample away from the
first reads, avoiding initial reference N regions:

```sh
samtools view your.bam | head -n 8000 | tail -n +4000 | \
  cut -f11 | fold -w1 | sort | uniq -c

gzip -dc your_R1.fastq.gz | awk 'NR % 4 == 0' | head -n 8000 | tail -n +4000 | \
  cut -c2- | fold -w1 | sort | uniq -c
```

Repeat with the new output filename to compare distributions. For CRAM, add
`-T reference.fa` to `samtools view`. These Unix shell examples report character
counts, not numeric Phred scores; subtract 33 from the ASCII character value.
The FASTQ example retains the source document's `cut -c2-`, which omits the
first base of each sampled read. Remove it to count every base. Short slices
need smaller `head`/`tail` bounds. A shell with `pipefail` may report SIGPIPE
when `head` intentionally ends a bounded stream.

This operation rewrites stored QUAL, not pileup quality output. Pileup applies
its own filtering and quality adjustments, so its distribution is not the
same check. The command's automatic preflight uses the first bounded slice
and can therefore differ from this manually selected sample.

## Schemes

### `illumina8` (default)

The called-base ranges and representative values come from Table 1 of Illumina's
[Reducing Whole-Genome Data Storage Footprint white paper](https://www.illumina.com/content/dam/illumina-marketing/documents/products/whitepapers/whitepaper_datacompression.pdf).
Its no-call category is separate from the called-base bins. Q0–1 are outside the
published 2-and-up ranges and remain unchanged here; qualities at N bases remain
unchanged regardless of their numeric value. Consequently the output can have
more than eight distinct scores when the input has unusual no-call qualities.

| Input Phred score | Output Phred score |
| --- | --- |
| N/no-call | Unchanged |
| Q0–1 | Unchanged |
| Q2–9 | Q6 |
| Q10–19 | Q15 |
| Q20–24 | Q22 |
| Q25–29 | Q27 |
| Q30–34 | Q33 |
| Q35–39 | Q37 |
| Q40 and above | Q40 |

The ≥Q10, ≥Q20 and ≥Q30 fractions are preserved, but ≥Q15 rises when Q10–14
map up to Q15; `rta3` preserves both ≥Q15 and ≥Q30.

### `rta3`

Illumina's [NovaSeq 6000 System quality scores and RTA3 software note](https://www.illumina.com/content/dam/illumina-marketing/documents/products/appnotes/novaseq-hiseq-q30-app-note-770-2017-010.pdf)
(DNA sequencing application note 770-2017-010) lists Q-values 2/12/23/37.
Their Phred+33 characters are `#`, `-`, `8` and `F`. To reproduce those values,
use `--bins 0-2=2,3-14=12,15-29=23,30-93=37`.

The `rta3` preset instead uses the stored values in the source document's
NovaSeq 6000 file samples: Q2 (`#`), Q11 (`,`), Q25 (`:`) and Q37 (`F`).
Some samples contain Q13 (`.`) instead of Q11; this preset always uses Q11.

**The conversion boundaries below are WGS Extract's, not an Illumina-published
conversion.** Instruments assign scores from predictive features, rather than
rebinning existing integer scores. Our boundaries retain exactly the fractions
of bases at or above Q15 and Q30, while using these four observed stored values.
N-base qualities remain unchanged in this scheme too.

| Input Phred score (called bases) | Output Phred score |
| --- | --- |
| Q0–2 | Q2 |
| Q3–14 | Q11 |
| Q15–29 | Q25 |
| Q30 and above | Q37 |

### Custom mappings with `--bins`

Instead of a named preset, pass comma-separated `LOW-HIGH=VALUE` ranges over
integer Phred Q0–93. An omitted upper bound means Q93, as in `30-=37`.
Ranges may be supplied in any order; the resolved mapping is recorded in
ascending order with explicit bounds. Every score from Q0 through Q93 must be
covered exactly once, with no gaps or overlaps. Each representative VALUE must
be within its own range (and hence within Q0–93). Negative numbers, values
outside a range, malformed entries and out-of-range bounds are usage errors
(exit 2). Bytes outside the valid Q0–93 encoding are never translated.

`--bins` and an explicitly supplied `--scheme` are mutually exclusive. With
neither option, the preset is `illumina8`. Presets use the same parser and
translation code as custom mappings; to express `illumina8` as a custom spec,
keep Q0 and Q1 in separate identity ranges:

```sh
wgsextract reads bin-quality --input sample.bam --bins "0-0=0,1-1=1,2-9=6,10-19=15,20-24=22,25-29=27,30-34=33,35-39=37,40-=40"
```

N-base qualities remain unchanged with custom mappings too. A custom mapping
may retain many levels or save no space; choose it to match the analysis you
have qualified, not just to make the smallest file.

## Measured effect on variant calls

We binned public GIAB HG002 DNBSEQ-G400 reads (chr20, about 30x, 40 quality
levels) and called variants with the default bcftools caller. RTG Tools
`vcfeval` compared the calls with GIAB v4.2.1 inside its confident regions,
matching genotypes and allowing for different ways to write the same variant.

| BAM | Size saved | Missed SNVs | False SNVs, all calls | False SNVs, QUAL ≥ 30 | SNV F1, all calls | SNV F1, QUAL ≥ 30 | Indel F1, all calls |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Original | — | 987 | 2,743 | 673 | 97.42% | 98.55% | 82.91% |
| `illumina8` | 34.5% | 986 | 2,879 | 670 | 97.33% | 98.55% | 82.83% |
| `rta3` | 54.1% | 1,001 | 3,457 | 675 | 96.93% | 98.53% | 82.78% |

Binning mostly added false SNVs with a low QUAL score (median about 5). `rta3`
added about five times as many as `illumina8`. If you call variants from a
binned file, filter on QUAL or keep the original reads. This is one sample, one
chromosome and one caller; other callers can respond differently.

On the same data, only the quality values changed: read order, names,
sequences, flags, positions, CIGARs, mates and tags matched for all 13 million
records. A 5-million-pair FASTQ sample from the same instrument shrank by 29.6%
with `illumina8`. Peak memory was about 0.1 GB for the largest process. At the
measured speed, a whole 30x genome takes about 3 hours and needs roughly
150 GB for the input and output together.

## Preflight and outputs

Before rewriting, the command samples at most 10,000 records or approximately
8 MiB of serialized reads per input. It reports the combined distinct quality
levels and record counts, and a compressed-size estimate based on
zlib-compressing each input's original and binned sample records. For paired
FASTQ, the reported saving estimate is the base-count-weighted mean of the
two estimates. This is not a prediction of the BAM/CRAM codec's saving; header
size, compression settings and the rest of the reads affect the actual result.
For small inputs, the output can be larger than the input.

Like `inspect`, it treats eight or fewer sampled quality levels as already
binned and refuses to write only when the sample contains at least 10,000
quality-bearing bases. Below that size it warns and continues, unless the
sample has no quality values to bin (for example, every BAM/CRAM QUAL is `*`),
in which case it refuses to write. This is a bounded-sample
heuristic, not proof of an instrument's scheme; a sufficiently large
low-diversity slice of full-resolution data can also be refused. There is no
override for this refusal. BAM/CRAM files with a `@PG ID:wgsextract-bin-quality*`
record are also recognised as already binned by `inspect` and refused by
`bin-quality`, regardless of sample size or level count. FASTQ has no embedded
marker: re-binning a binned FASTQ is not detected when it has more than 8 levels.

Existing destination alignment indexes are refused even when the output BAM
or CRAM is absent. This includes short-name indexes such as `sample.bai`,
which may belong to another alignment; no index is deleted. Choose a different
output name instead.

Default outputs are `<input stem>_illumina8.bam`, `.cram` or `.fastq.gz` (or
`_rta3` or `_custom`), in `WGSEv6/` beside the primary input. Existing `WGSEv6/` and legacy
`wgse/` folders are reused. `--outdir` or the configured output directory selects
another folder; `--output` and `--output-r2` select explicit new filenames.
Explicit outputs must retain the input format: `.bam` for BAM, `.cram` for CRAM,
or `.fastq`/`.fq` with an optional `.gz`, `.bgz` or `.bgzf` suffix for FASTQ.
No existing read output, input or reference is replaced. Files are staged
in the destination folder and published only after the complete rewrite;
paired publication is guarded and rolls back if either destination conflicts,
removing only files whose identity still matches this run's publication.
On FAT/exFAT, file IDs can be reused even while the published file is held open.
Rollback can therefore mistake another writer's replacement for this run's
output and remove it. Avoid concurrent writes to the same output names on
these volumes.
Publication moves the staged file without a second byte copy, including on
volumes without hard links such as exFAT/FAT. Native exclusive rename protects
against destination races when supported (including Windows). On Unix volumes
without exclusive rename, publication uses the existing lock-and-check guarantee:
other WGS Extract publishers cannot race it, but an unrelated program creating
the destination between the check and rename can have its file replaced. Avoid
concurrent writes to those destination names.

The normal [result manifest](result-manifest.md) records the preset name (or `custom`), exact resolved ranges, SHA-256
input digest, input sizes, total size before and after, actual percentage saving
and the sampled quality levels. The command prints the saved paths and sizes.
