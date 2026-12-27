# Experimental FASTQ archive codec (#1432)

This is a standalone research program, not a reader or writer for the shipped
[`.wgfq` v1 format](../../docs/fastq-archive.md). Use disposable copies of
trusted test fixtures. The bitstream can change. Keep the original files.
It writes experimental version 3, which adds gapped predictions: a read can
shift its reference cursor to model a short insertion or deletion. Restore
still reads version 2 archives. There is no compatibility promise yet.

Run from this directory with Go 1.27. The program uses only the standard
library. No cgo, external aligner, network access or installation is required.

```sh
go test ./...
go run . encode sample.experimental R1.fastq R2.fastq
go run . decode sample.experimental restored1.fastq restored2.fastq
go run . -ref local.fa encode mapped.experimental R1.fastq R2.fastq
go run . -ref local.fa decode mapped.experimental copy1.fastq copy2.fastq
```

Omit the second FASTQ path for single-end reads. Use plain, four-line FASTQ,
not gzip or BGZF. Outputs must be new paths on filesystems with hard links.
The program checks the per-block CRCs and both plaintext SHA-256 digests
before publishing restored mates. These checks detect corruption, not forgery.

`-ref` selects the local-reference profile. Keep that FASTA available and
unchanged during use. Restore requires the same contig names, order and exact
sequence bytes, even if every block used escapes. Wrapping and header comments
can differ. Reference input is plain FASTA with fewer than 2³² total bases.
Restore parses the FASTA once while worker threads hash each completed contig
by rereading it through the parsed layout. The contig names are reread at their
recorded offsets for the identity, then predictions read spans from the same
file. Encode opens the FASTA the same way, then places the reads in groups. For
each group of up to `-group` MiB of FASTQ (default 160) it indexes a few seeds
per read and reads the whole FASTA in order past that index, after one extra
pass that finds repeated seeds. A larger group needs fewer passes and more
memory; the archive bytes are the same. Blocks with almost no reads of 31 to
1,024 bases, such as long reads, skip the pass. Neither program creates SAM or
an on-disk reference index.

Blocks are encoded and restored on `GOMAXPROCS` workers and written in order;
the archive and restored bytes do not depend on the worker count. Restore
keeps up to `GOMAXPROCS` + 2 restored blocks of up to 24 MiB each in memory.

`archive.go` frames the stream, `block.go` selects and reassembles columns,
`reference.go` defines identity and coordinate lookup, and `locate.go` places
groups of reads. `testdata/edge.hex` is a literal two-mate archive independent of the encoder's compression choices.
