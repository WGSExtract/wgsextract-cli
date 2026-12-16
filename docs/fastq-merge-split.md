# Merging and splitting FASTQs

Vendors rarely deliver a sample as the one pair of FASTQs an aligner wants.
Nucleus Genomics sends a NovaSeq X sample as 16 files, an R1/R2 pair per lane
(`sample_S16_L001_R1_001.fastq.gz` to `_L008_R2_001`). A 30x genome is often
sequenced on more than one run (flowcell). Some files are interleaved, and some
vendors merge runs into one file: DANTE has merged a WGS and an exome run, and
even two samples. `reads merge` and `reads split` handle both directions, and
neither changes its inputs. In the app they are **Merge FASTQs** and **Split
FASTQ** under **FASTQ Management** on **FASTQ: Extract & Transform**, working from
**FASTQ R1**.

## Describe

`fastq info --input <any one file>` (or `info --input <any one file>`) finds
the sample's FASTQs the same way merge does and prints, without writing
anything, each file's compression, mate, lane, run and read count, and the
sample's layout (paired, interleaved or single-end), total reads and bases,
read length, mean base quality, sequencer and platform. Read counts are exact
for small files and estimated from the first few megabytes otherwise, so it
takes seconds on any size of sample. In the app it is **FASTQ Info** on
**FASTQ: Analyze & Report**.

## Merge

`reads merge --input <any one file>` (or `reads merge <any one file>`) finds the sample's other FASTQs beside
it: the files whose names differ only in the read token (`_R1`, `_1`), the lane
token (`_L001`, `_L01`) and Illumina's chunk number (`_001`). Each file's run
and lane come from its first read name: the flowcell and lane of an Illumina
(Casava 1.8 or later) or MGI/DNBSEQ name, else the file name.

- `--merge-lanes` joins the lanes of each run into one file per mate.
- `--merge-runs` joins different runs too. Without it, runs stay apart and
  each output name gains `_<flowcell>`, so a WGS and an exome run are never
  mixed by accident.
- `--interleave` writes each pair's reads alternately into one file, checking
  that the mates' names agree.

A lane's chunks are always joined. R1 and R2 are joined in the same order
(run, lane, chunk), the order the Nucleus instructions ask for, and the
command refuses files that don't pair up or merged mates whose read counts
differ. The output is decompressed and recompressed as BGZF rather than
byte-concatenated: concatenated gzip files are valid, but not every tool reads
them. Outputs are `<sample>_R1.fastq.gz` and `_R2`, `<sample>_interleaved.fastq.gz`,
or `<sample>.fastq.gz` for single-end reads, with each one's `reads` in the
result manifest.

## Split

`reads split --input <file>` reads every record and sends it where its own name
says:

- `--split-pairs` splits an interleaved file into R1 and R2, by each read's
  mate (`1:N:0` or `/1`), else by alternation.
- `--split-lanes` writes each lane to its own files.
- `--split-runs` writes each run (flowcell) to its own files, which
  disentangles a file that mixes runs or samples.

Parts are named `<sample>[_<flowcell>][_L<lane>][_R1|_R2].fastq.gz` and listed
with their read counts. Reads whose names give no run or lane go to `unknown`
files with a `fastq_split_unknown_origin` warning, and pairs whose counts don't
match are a `fastq_split_unpaired` warning. A file with nothing to split (one
run, one lane, not interleaved) is refused, which itself answers whether a
vendor's file mixes runs.
