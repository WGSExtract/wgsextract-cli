# My Genomes library (`mygenomes`)

My Genomes catalogs every person's test results: one entry per tester, with
the lab's original files and everything WGS Extract makes from them.
Microarray raw data from people with no sequencing results goes under
**Microarray Singlets**, one row per file.

The library is the `mygenomes_library` folder (the dataset library, by
default `mygenomes/` in the user's workspace). Each entry is a subfolder. It
holds the entry's catalog (`genome-config.toml`) and the outputs made for it,
so `--genome ID` works for every entry. Lab files are only referenced: they
stay where they are, and WGS Extract writes nothing next to them except the
index files that tools need beside the data.

```text
mygenomes/
  Joe Bloggs/
    genome-config.toml        # catalog: entry facts, primary files, file list
    wgsextract.sample.toml    # sample facts (sex, platform, ...)
    JB12345_idxstats.txt      # outputs
  Microarray Singlets/
    Ann Smith/genome-config.toml
```

## Adding results

Preview, then add:

```sh
wgsextract library scan /data/lab-results --json > plan.json
# edit plan.json if needed, then
wgsextract library import plan.json
```

`library add PATH...` scans and adds in one step. Add `--only KEY...` to
add only some of the proposals: each has a `key` in the scan (its sample ID or
name, in lower case), and `--only` takes several keys and may be repeated.
`library add FILE... --entry ID` adds exactly those files to an entry.
`library add --name NAME` makes an empty entry.

A scan reads only file names and headers, so even a large tree takes
seconds. It never follows a symbolic link inside the folders it scans: the
plan's `skipped_links` and the line "Skipped N symbolic links" count them,
so scan the folders they point to separately. A file or folder you name
through a link is still scanned. A scan skips reference libraries and DNA-test
header templates, and stops 64 folders deep or after 2,000,000 entries; a
plan from a scan that stopped early has `limited`, naming the limit it hit.

On Windows and macOS, scans don't open files marked online-only by the
filesystem and leave them unselected in the plan. If any selected file is
online-only when you import, nothing is added. Make those files available on
this device or unselect them before retrying. A scan groups files like this:

- **Lab sample IDs.** Labs name every file of a test after the ID they
  assigned, e.g. `70123456789012.bam` and
  `70123456789012_SA_L001_R1_001.fastq.gz`. Header sample names count too, so
  `results.vcf` joins the BAM whose ID its header names. Builds, lanes, reads,
  dates and chip versions are not taken for IDs.
- **Folders.** A folder with one test gives all its files to that test,
  outputs from older versions (`Dante_WGSEv4_Comb.txt`) included.
  Folders holding several testers are split by ID. Output folders (`WGSEv6/`)
  belong to the folder they sit in.
- **Other files** such as coverage reports join the test whose file name they
  extend.
- **Microarray raw data** joins the sequencing test whose ID it carries.
  Otherwise it is a singlet, grouped by the tester's name in the file name:
  `AncestryDNA_v2_Mary_Jones_2018-01-22.txt` and `23andMe_Mary_Jones.txt` are
  one tester, and `BettyAnn` matches `Betty Ann`. Vendor names and the
  folder's own name are ignored. A Harvard PGP `hu` ID identifies a tester.
- **Generated files** are never singlets. A chip file WGS Extract made stays
  with the entry of its source.

Results already in the library are proposed as additions to their entry
(`existing`), so rescanning a tree only adds what is new.

### Editing a plan

`scan --json` writes a plan (`wgsextract.mygenomes-plan/1`): proposed
`entries` and `singlets`, each with a `name`, `sample_id`, `folder` and its
`files`. Before importing you can:

- change a `name`;
- set `"include": false` on a proposal or on one of its files to leave it
  out;
- set `existing` (or `merge_into`) to an entry ID to add the files to that
  entry, e.g. to merge two tests of one person.

## Listing

`library list` gives one row per entry: name, sample ID, sex, build, depth,
file count, disk use (indexes included), and which result kinds it holds (FASTQ,
BAM/CRAM, VCF, microarray RAW, FASTA). Microarray Singlets are summarized in
one row.

`library show ID` lists an entry's files. Lab originals come first, then
outputs. FASTQs, alignments, VCFs and microarray raw data come before other
files. Each row has its index files, the facts read from its header (build,
sample names, chip vendor) and whether it still exists.
`library show "Microarray Singlets"` lists every singlet file with its
tester.

## Outputs and measurements

Adding a lab file to My Genomes does not move it or change the default output
folder. WGS Extract writes to `WGSEv6/` beside the original unless you choose
another folder. See the [output location rules](standards/output-locations.md).

After a successful run, outputs outside the entry’s folder are added to its
catalog as generated files. Files in the entry’s folder already belong to it.
Run records (`manifests/`) and index files are not listed.

`info` keeps its top-level figures with the file it measured: mean depth,
mapped reads (millions), gigabases, read length, paired, sequencer, reference
model and sex (`microarray identify`: probes, no-calls, chip). `library show` lists
them under each file's `stats`. `library list` gives each entry the depth
and, when no sex is recorded, the sex `info` measured, both from its default
alignment.

## Changing and removing

- `library set ID --name ... --sample-id ... --first-tested 2021 --sex
  female` changes an entry's facts.
- `library set ID --primary FILE` picks the alignment, VCF or FASTQ that
  `--genome ID` uses. On import, the largest complete lab file of each kind
  is chosen; partial VCFs (chrY, CNV, SV) are not.
- `library set ID --lab FILE ...` or `--generated FILE ...` marks files
  as the lab's originals or as made from them, when the import guessed
  wrong. A file the entry's folder holds is catalogued as it is marked.
- `library remove ID --file FILE ...` stops listing files. Nothing is
  deleted.
- With `"Microarray Singlets"` as the ID, `--file`, `--lab` and
  `--generated` change each file in its own tester's entry.
- `library remove ID` removes an entry's catalog. If its folder holds
  outputs, add `--remove-outputs` to delete them too. An entry folder that
  holds lab files (an older `--genome` folder) is never deleted.

Lab files are never deleted by any `mygenomes` command.

## Migrating saved manifests

`wgsextract library migrate [PATH ...]` rewrites retired command and HTTP
operation names in existing result manifests, personal reports, saved job
records, last-run records and matching `wgsextract.cohort/1` SHA-256 bindings
in place. Automatic startup migration covers configured library, output,
workspace and allowed folders, so pass extra `PATH` arguments when you keep
older `WGSEv6/` output folders or cohort documents elsewhere. The command is
idempotent and skips the server jobs folder while a server holds its lock.

## In the app

**My Genomes** is the first page in the sidebar. Its table lists the
library as `library list` does, with the kinds of file each entry holds
(FASTQ, BAM/CRAM, VCF, RAW, FASTA) in small text under its sample ID, and
each row has these buttons:

- **Select**, left of the name, makes the entry the one you are working on. Its name shows
  above **Basic / Advanced**, and its default BAM/CRAM, VCF, FASTQ and
  microarray files fill the file fields of every page. **×** beside the name
  clears the selection; the file fields keep their values.
- **Open** on **Microarray Singlets** lists the singlet files. **Select** on
  one picks that tester and fills only the RAW file field.
- **Remove** removes the entry's catalog (**Remove and delete outputs**
  when its folder holds outputs).

Selecting an entry opens **Library Entry Content** below the table. There,
**Update** changes the entry's name, sex and first test date, and **Add File**
adds a file. Under **Current File Entries in Library Entry** the entry's files
are listed as `library show` does, with the depth and reads `info`
measured. In the list, **Use by default** makes a file the one `--genome` uses. Check files by the box at the left of each (the box in the
heading checks all the files shown) and act on them with the buttons below
the list: **Remove** stops listing them, nothing is deleted; **Mark
Generated** and **Mark Lab** say whether they are the lab's originals; and
**Close** hides the entry's files.

**Add Library Entry** scans a folder and lists what it proposes under
**Proposed Entries**, as `library scan` does. **Add** on a row adds just
that proposal (`add --only`). Check proposals by the box at the left of each
(the box in the heading checks them all) and act on them with the buttons
below the list: **Add Selected** adds them, and
**Remove from Proposed** takes them off the list without touching their
files; a later scan that no longer finds them forgets they were removed.

### Choose a read pair

`library set SAMPLE --primary sample_R1.fq --primary sample_R2.fq` selects the
labelled pair together. A single `--primary` read file is an anchor: only its
matching mate in the same folder can be inferred. Files from another folder
require an explicit pair choice.

For unlabelled files, or to state the two positions yourself, use:

```sh
wgsextract library set SAMPLE --r1 reads-one.fq --r2 reads-two.fq
```

Give both flags. Do not combine them with a FASTQ `--primary` edit in the same
call; alignment and VCF `--primary` edits may coexist. The files must belong to
the entry, and the pair must name two distinct, available files. This chooses
defaults; it does not move or rewrite the reads, and matching filenames do not
prove that the file contents are mates.

A missing or unmounted saved file stays selected but unavailable. Another lane
or an unlabelled file does not replace it. Removing R1 from an entry leaves R2
incomplete until its matching R1 is available or you choose a new pair. Removing
R2 clears that slot and keeps the existing R1-only behavior. Commands that only
use alignments or variants do not add or repair read defaults.

Removing R2 does not infer another mate during the removal call. A stored
R1-only default is still an anchor, not a permanent single-end setting: a later
`--genome` read command may find another eligible mate. For an explicit
single-end run, use `reads align --r1 PATH` or `qc fastp --r1 PATH` without
`--r2` or `--genome`. There is no new persistent single-end marker.
