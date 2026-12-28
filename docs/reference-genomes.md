# Reference genomes: where they come from

`wgsextract ref get CODE` (and the app's Library page)
downloads a genome from the first source in the catalog
(`src/wgsextract_cli/assets/reference/seed_genomes.csv`) that works.
For most genomes that is a copy in this repository's GitHub releases. The
original source (NCBI, EBI, UCSC, AWS) is listed after it as an `-Alt` row,
and the install falls back to it automatically. The original servers have
been slow and unreliable, so the copies come first (#701).

For annotation resources, gene maps and benchmark downloads, see
[download mirrors and source rights](resource-mirrors.md). Their separate
audit deliberately excludes restricted or unclear third-party data.
For out-of-band updates to data packs and the reference genome catalog via
`data-catalog.json`, see [remote data catalog](data-catalog.md).

## Listing the library

`wgsextract ref list` shows every catalog row (one per source) with
its state in your library: installed (with its `.fai`), unindexed, incomplete
(a `.partial` download) or missing, and its size on disk. `--json` prints it as
the result manifest's `details` (fields in [api.md](https://wgsextract.github.io/wgsextract-cli/api.html), `library_list`).
Each JSON row includes `terms`: the source-rights record's upstream source,
licence or policy, terms URL, requested credit and known restrictions. For
an unspecified grant, `reason` says what has not been established. `url`
still names the actual download, which can be a mirror. See the
[data source-rights inventory](data-source-rights.md) for related assets.

`--remote-sizes` also looks up each genome's download size from its source
(HTTP `HEAD`, FTP `SIZE`; each network wait times out after 4 s, and the
lookup gives up after 8 s). Sizes found are kept for 30 days in the library's `.remote-sizes.json`,
and later listings show them without going online.

Use `--list --catalog-only` to see the shipped catalog without reading a
local library. For a local inventory of genomes and annotation assets
without opening FASTAs, use `wgsextract ref status --inventory-only`.

## Save a minimap2 index for long reads

To avoid rebuilding the same index on every alignment, choose the preset you
use for your reads. For Oxford Nanopore reads, run this once:

```sh
wgsextract ref index --ref hs38.fa.gz --aligner minimap2 --preset map-ont
```

For PacBio CLR use `map-pb`; for HiFi use `map-hifi`. Each preset needs a
separate index. On hs38, allow **6–8 GB of free disk space per index** and
about **13 GB of RAM once** to build it. Windows can need about 15 GB of
committed memory. WGS Extract checks space before building. `ref index`
still defaults to bwa. No command downloads a minimap2 index.

If the computer lacks enough memory to build the index, copy or download a
matching pair from a trusted source. Put both files beside the **exact same
FASTA** (including its compression). For the example above they are
`hs38.fa.gz.map-ont.mmi` and `hs38.fa.gz.map-ont.mmi.json`. Keep the
FASTA and its `.fai` too. `ref status` and the app's reference list show
which pairs are present, not whether they have passed verification.

`reads align` and `reads realign` automatically use the matching pair when
running minimap2, including the native CPU and CUDA versions. `ccs` maps to
`map-hifi` and `subread` to `map-pb`. This does not change which aligner runs.
Short reads (`sr`), pbmm2 and Parabricks (`--gpu`) do not use these files.
Use `--dry-run` to see the selection. To stop using a pair, move both files
out of the folder while no alignment is running.

On first use of a copied pair, WGS Extract checks both SHA-256 digests and
checks that the index has one part, contains sequence data and matches the
reference contigs in order, including ALT and decoy contigs. As with the FASTA,
minimap2 does not use bwa's `.alt` file. Later runs check the metadata,
header and local file identities. A change triggers full verification again.
On exFAT, FUSE, network drives and unknown filesystems, WGS Extract reads
both files once per run to verify them, unless that run already checked the
FASTA and can tell that it has not changed since. For hs38 and `map-ont` that is about
8 GB, or at least 80 seconds on a 100 MB/s USB or network drive. Each chunk
checks file identity before and after mapping instead of repeating those
checksums. minimap2 still loads the index for each chunk. Do not edit or sync
an index during a run: some drives cannot reveal a same-size change if the
timestamp is restored. Without a usable file ID, size and modification time,
WGS Extract cannot use the saved index.

If the index changes while minimap2 is reading it, WGS Extract discards
that alignment or chunk even when the original bytes are back. For inputs
it can read again, it retries once with a freshly verified index or, if
resources permit, builds from the FASTA. If the input cannot be replayed,
the reference changes or the retry fails, it stops without publishing the
suspect result. Earlier completed chunks remain available.

Only minimap2 engine `2.31-r1302` has been checked for compatibility.
A damaged or mismatched pair produces a warning and the normal FASTA path;
move the files to a safe location before running `ref index` again. WGS Extract
only removes or replaces an index if its metadata and file checksum match.
On Windows and filesystems without exclusive rename, another program could
still replace a file between the final check and deletion.
See [memory estimates](resource_estimates.md#minimap2-long-reads)
for the limits of this saving.

## Detecting the genome build

Build detection prefers sequence-dictionary signatures and chromosome lengths
over name hints. When only a file or reference-folder name is available, only
that name is considered, not its ancestor folders. Build identifiers must be
separate tokens (for example `sample_GRCh38.bam`), with catalog variants such
as `hs37d5`, `hs38d1s` and `CHM13v2.0` recognized. An unknown build stays unknown;
placing it under a folder named `hg19` or `chm13` does not identify it.

FASTA descriptions and assembly tags, and VCF reference/assembly metadata,
remain build evidence. Tool command-history lines in VCF headers are not.

## Contig names

Chromosomes are recognized as `1`, `chr1`, or their RefSeq or GenBank
accession in GRCh37, GRCh38 or T2T-CHM13v2.0 (`NC_000001.11`, `CM000663.2`),
taken from NCBI's assembly reports. An accession's version identifies its
assembly, so `NC_000001.10` (GRCh37) never matches `NC_000001.11` (GRCh38),
and a version of neither is not recognized. A chromosome's accession also
identifies a VCF's build when its header gives no contig lengths, and a
`--build` or `--ref` of another build is refused. CHM13's mitochondrion
(`CP068254.1`) is as long as the rCRS but starts at another position, so it is
not matched to `chrM` except when making a microarray file from CHM13 data.

A file must name all its chromosomes this way, from one build. If any one input
file mixes accessions with `chr1` or `1`, mixes builds, or has only a
mitochondrial accession, the command treats every accession as an ordinary
contig name.

Sex-chromosome ploidy follows the same names. `microarray make` refuses an
alignment with no recognized chromosome.

Variant calling still needs a FASTA with exactly the alignment's names
([calling reference](calling-reference.md)). Unplaced, ALT and patch contigs
are not translated.

## Verification and gene maps

The CLI refuses to open online-only reference files or their sidecars on macOS
and Windows without approval. Make the named files available on this device
first, or pass `--allow-online-only PATH` once for each file you want to let the
cloud provider download during that run. On macOS, pass the path exactly as
listed in the refusal. An approval path cannot contain `..` components, which
can point at a different file when a folder is a symbolic link. A reference
path with `..` still works when the file is local, but not when it is online-only
or its cloud status cannot be confirmed. A folder or a FASTA approval does not
also approve the files in the folder or the FASTA's indexes and checksum receipt.
This does not change how the CLI handles ordinary sample inputs you select, or
approve separate downloads from a public reference site.

`ref check` checks gzip integrity, the FASTA index and catalog
sequence-dictionary signature, failing on mismatch.
`ref get` also verifies the signature after indexing.
The catalog's `md5` is a sequence-name/length dictionary signature,
**not a FASTA content checksum**.

### N counts

Depth and breadth leave out each reference's N (unsequenceable) bases,
counted from that reference's own FASTA, upper- and lowercase alike. The
release ships the counts of every catalog genome in
`assets/reference/reference_ncounts.tsv`, read at run time, keyed by FASTA
file name and sequence-dictionary signature (two FASTAs can share a
signature, so one could mask regions the other doesn't). Installing a genome
the release didn't measure counts its Ns once, into the library's own
`genomes/reference_ncounts.tsv`.

`info` and genotype QC take the counts for a `--ref` FASTA from its entry
under the header's signature, else from that FASTA's own `_ncnt.csv` (`ref
count-ns` writes it and `_nbin.csv` beside the FASTA, or in `--outdir`; only
rows with a length apply), else from its entry under its name alone; never
from another genome. Without `--ref`, they use the entry for the header's
signature. A contig gets a count only at the length it was measured at, and
none when two of the header's contigs share a name (chr1 and 1). Otherwise
they warn `n_counts_unavailable` (`n_counts_ambiguous` when genomes sharing
the signature differ) and leave the N gaps in; run `ref check --count-ns` on the
reference's FASTA and pass it with `--ref`. Maintainers regenerate the
shipped table with `scripts/gen_reference_ncounts.py`.

Gene-name filtering (`--gene`) requires `data get gene-map` maps for hg19/hg38;
T2T is rejected. Rebuild maps installed by older versions with `data get gene-map`.
The same download also keeps UCSC refGene's RefSeq transcripts (primary
contigs only) as `downloads/transcripts_<build>.bed.gz`, a BGZF BED12 with a
tabix index whose name column is `SYMBOL|ACCESSION` and whose thick part is the
CDS. The genome viewer shows them as the **RefSeq transcripts** track, and
[`lookup gene`](variants.md#one-gene) reads a gene's exons from them; a library
whose gene maps came from an older version gets them by running `data get gene-map`
again.

### Offline cytobands

The library viewer can display chromosome ideograms from UCSC's public
`cytoBand` data. Install the appropriate assembly explicitly:

```sh
wgsextract data get cytobands --build hg19
wgsextract data get cytobands --build hg38
```

Use the same `config.toml` as the desktop, or pass `--ref /path/to/reference-library`.
Without `--download`, the command validates the installed asset offline;
missing or invalid data produces an error naming it and the explicit command.
It does not inherit the persistent download opt-in. Tables are installed as
`downloads/cytobands_hg19.tsv` and `downloads/cytobands_hg38.tsv` in the configured
reference library. The viewer never downloads them.
Validation-only runs record the table as an input and leave its installation
manifest unchanged. The default is the configured reference library even when
`reference_fasta` points elsewhere; only an explicit `--ref` FASTA selects its
containing library. Repair hints retain the selected library and configuration.

The installer checks pinned SHA-256 snapshots of `cytoBand.txt.gz`, gzip
integrity, five columns, zero-based half-open coordinates, continuous chromosome
coverage, band names and stains before publishing the table atomically.
Only primary chromosomes 1–22, X and Y are retained; UCSC's unbanded alternate
contigs are validated but excluded. Partial downloads use the standard
URL-bound resume helper. UCSC changing a snapshot requires a reviewed pin update,
not accepting unchecked replacement bytes.
Downloads and publication are serialized per assembly. Completed archives use
private staging without replacing user archives; new public tables follow the
process umask. Installed tables must stay within the library, use LF or CRLF
row endings and contain at most 10,000 primary bands, matching viewer validation.

Source URLs are under
`https://hgdownload.soe.ucsc.edu/goldenPath/{hg19,hg38}/database/cytoBand.txt.gz`.
The [UCSC download terms](https://hgdownload.soe.ucsc.edu/downloads.html#terms)
permit use of downloaded data for any purpose except directory-specific
exceptions; see the [database README](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/database/README.txt)
and assembly credits. These are annotation data, not UCSC's separately licensed
Genome Browser software. Credit UCSC and its assembly contributors. No new
redistribution mirror is introduced.

## Download safety

Reference HTTP downloads resume only explicit `.partial` files bound to
their source URL and to the version of the file the server named (a strong
ETag, else a Last-Modified date at least a minute older than the reply) by
a `.partial.source` sidecar. Segmented downloads record the URL hash, that
version and per-segment progress in `.partial.segments`. A resume asks for the rest of that version only
(`If-Range`): a file replaced at the same URL, even by one of the same size,
downloads again from the start instead of mixing old and new bytes. Without a
version from the server, a partial restarts unless a pinned SHA-256 will check
the result, and a large file is fetched over one connection. Legacy or invalid
state and changed URLs cause the download to restart.
Refreshing a complete file starts from zero and preserves it until replacement
finishes and passes available checksums, then publishes atomically.
Diagnostic URLs omit userinfo and queries, while requests keep the original
URL. MD5-pinned benchmark files enter the dev cache only after verification.

## The test genome

`wgsextract library examples get --test-genome` downloads and verifies the small
HG00096 dataset. Its human-readable status identifies it as **WGS Extract hg19
mini benchmark genome**, the same title shown by the app. The status and path
are also available in the JSON result's `details`.

## Shared-library permissions

On POSIX systems, new `.lock` and `.guard` coordination files use `0666`
filtered by the process umask. For a group-writable reference library, use a
shared group, writable directories and a umask such as `0002` for every writer.
Existing guards keep their permissions. If an older guard denies access, ask
its owner or administrator to grant the shared users read/write access to the
named file and access to its directory. Do not delete guards while any run may
be using the library: replacing a guard can break locking between processes.

## Deleting a genome

`wgsextract ref remove CODE` (or the file name, such as
`hs38.fa.gz`) deletes a catalog genome from the library's genomes folder, as
the app's Library page does: the FASTA, a partial download, its `.fai`,
`.gzi` and `.dict`, the bwa, bwa-mem2 and saved minimap2 indexes, dense suffix-array files,
their run manifests and an interrupted index build's staging folders. Its N
counts stay, since the library bootstrap ships them for every catalog genome.
Only files in the genomes folder itself are deleted; a link there is removed,
not what it points to. While another run builds its bwa index or dense
suffix array, the delete is refused. With `--json`, the result's `details`
lists the deleted paths and the bytes freed (fields in [api.md](https://wgsextract.github.io/wgsextract-cli/api.html),
`library_delete`).

## How a copy is made and checked

- **Made like an install:** the [Mirror reference genomes](../.github/workflows/mirror_reference_genomes.yml)
  workflow installs each genome from its original source exactly as a user's
  install does, using `scripts/mirror_reference_genomes.py`. It recompresses
  the file to BGZF, indexes it and checks its sequence-dictionary signature
  against the catalog's. Then it uploads the BGZF file under its catalog name
  to a `reference-genomes-N` release.
- **Same sequences:** the copy holds the original's sequences unchanged; only
  the compression differs.
- **Pinned:** the catalog's `SHA256` column pins each GitHub copy.
  - A download that doesn't match is discarded, and the next source is tried.
  - The install also checks the genome's signature, whichever source it came
    from.
- **Older copies:** the `v0.1.0` release copies (hs38, hs37, the hs38d1
  variants and others) predate the workflow and are pinned the same way.
- **Adding a genome:** run the workflow with the genome's file name, then
  record its row with
  `python scripts/mirror_reference_genomes.py catalog TAG RECORD.json...`
  (the records are in the release's `records.tar.gz`).

## Sources and terms

The genomes are public data. Recompressing a file doesn't change its terms.

| Original host | Genomes | Terms |
| --- | --- | --- |
| T2T Consortium (AWS) | T2T-CHM13 v2.0 (masked Y PAR `T2Tv20` and unmasked `T2Tv20u`) and drafts v0.9 to v1.1, HG002 XY v2.0 and v2.7 | Public domain (CC0); citation of the T2T Consortium is requested ([CHM13](https://github.com/marbl/CHM13#data-reuse-and-license), [HG002](https://github.com/marbl/HG002#data-reuse-and-license)) |
| Human Pangenome Reference Consortium (AWS) | CHM13v11Y (HPP freeze 1) | Public domain, under the HPRC's [data-use protocol](https://humanpangenome.org/data-use/) |
| NCBI and 1000 Genomes | GRCh38 analysis sets, hs37d5, human_g1k_v37, T2T-CHM13 (GCA_009914755.4), dog and cat RefSeq | "NCBI places no restrictions on the use or distribution of the GenBank data" ([policy](https://www.ncbi.nlm.nih.gov/genbank/)); submitters may hold rights |
| UCSC | hg19, hg38 | hg19: "freely available for public use" ([README](https://hgdownload.soe.ucsc.edu/goldenPath/hg19/bigZips/README.txt)); hg38 follows NCBI's terms ([README](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/README.txt)) |
| Ensembl and GENCODE (EBI) | GRCh38 and GRCh37 top-level and primary assemblies | "Available without restriction"; EBI adds none ([terms](https://www.ebi.ac.uk/about/terms-of-use/)) |

**Not copied:**
- **JHU's Puerto Rican PR1 assembly (`THG1243v3`):** it states no licence.
- **YSEQ's `hg19.zip` and `hg38_CP086569` (`hg37`, `THGySeqp`):** YSEQ publishes no terms for them.

These download from their original source only.

**hs38DH:** `GRCh38_full_analysis_set_plus_decoy_hla` includes HLA sequences
from IMGT/HLA, whose [licence](https://www.ebi.ac.uk/ipd/imgt/hla/licence/)
is CC BY-ND, explicitly asks people not to mirror the data, and requires
permission to redistribute modified data. The composite FASTA is therefore
excluded from the new benchmark mirrors (the coordinate-only `.fai` may be
copied). Its copy in `v0.1.0` predates #701 (reference-genome mirrors) and
remains under review there.

GitHub limits each release file to 2 GiB. Every genome's BGZF file fits.
