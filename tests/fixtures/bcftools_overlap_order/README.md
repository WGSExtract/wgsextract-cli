# Public four-read overlap-order reproduction (#3173)

`reads.sam` contains two overlapping pairs from public GIAB HG002, not a
private sample. Provenance was traced through untracked evidence retained for
[#3052 (BWA-MEM3 qualification)](https://github.com/WGSExtract/wgsextract-cli/issues/3052):
`scratch/3052/minipc/prepare.py` (`CheckedSource`) and `fastq.json` (not shipped
in a fresh checkout):

- Base URL: `https://storage.googleapis.com/brain-genomics-public/`
- R1: `research/sequencing/fastq/novaseq/wgs_pcr_free/30x/HG002.novaseq.pcr-free.30x.R1.fastq.gz`
  (25,664,092,287 bytes, MD5 `53a0e35f487d903fd3edffed735b1cd7`).
- R2: `research/sequencing/fastq/novaseq/wgs_pcr_free/30x/HG002.novaseq.pcr-free.30x.R2.fastq.gz`
  (26,634,286,830 bytes, MD5 `387b1cf1d39bdf3505aa59ac27097c39`).

These are source-object pins, not checksums of this reduced fixture. Original
public read names, sequences, qualities and tags are retained from the #3052
alignment, with only contig and coordinates changed. The read-group label
alone was not used to establish provenance.

`ref.fa` is the uppercase 800-base window chr22:27407301-27408100 from public
UCSC hg38 `https://hgdownload.soe.ucsc.edu/goldenPath/hg38/chromosomes/chr22.fa.gz`.
The #3173 research verified the region against the alignment reference's ENA
MD5 sequence; full-contig identity was not assumed. Both reads' POS and PNEXT
are reduced by 27,407,300; chr22 is renamed `ref`. The variant anchor is now
353. Full reference and command-line headers were omitted; no local paths or
private records are included.

Run with locked bcftools 1.25 / HTSlib 1.25 and samtools 1.25:

```sh
bash tests/fixtures/bcftools_overlap_order/reproduce.sh "$PWD/out/3173/repro"
```

Verified on Linux x86-64 and macOS Apple silicon, including the system Bash
3.2.57. The empty-array expansion is compatible with Bash 3.2 under `set -u`.
The native reproduction test skips Windows (where `bash` may launch WSL).
Upstream report: [samtools/bcftools#2644](https://github.com/samtools/bcftools/issues/2644).

The script swaps only the two second mates tied at position 396. With overlap
correction enabled, original versus swapped QUAL is 73.0009 versus 61.0008,
and PL is 73,6,0 versus 61,6,0. Both retain C→CA, GT 1/1, DP 2, AD 0,2.
With diagnostic mpileup `-x`, both give the original confidence. Do not use
`-x` as an equivalence workaround. This fixture records the pinned upstream
behavior, not a desired scientific invariant for future corrected versions.
