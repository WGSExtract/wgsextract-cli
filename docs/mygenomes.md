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
wgsextract mygenomes scan /data/lab-results --json > plan.json
# edit plan.json if needed, then
wgsextract mygenomes import plan.json
```

`mygenomes add PATH...` scans and adds in one step. Add `--only KEY...` to
add only some of the proposals: each has a `key` in the scan (its sample ID or
name, in lower case), and `--only` takes several keys and may be repeated.
`mygenomes add FILE... --entry ID` adds exactly those files to an entry.
`mygenomes add --name NAME` makes an empty entry.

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

`mygenomes list` gives one row per entry: name, sample ID, sex, build, depth,
file count, disk use (indexes included), and which result kinds it holds (FASTQ,
BAM/CRAM, VCF, microarray RAW, FASTA). Microarray Singlets are summarized in
one row.

`mygenomes show ID` lists an entry's files. Lab originals come first, then
outputs. FASTQs, alignments, VCFs and microarray raw data come before other
files. Each row has its index files, the facts read from its header (build,
sample names, chip vendor) and whether it still exists.
`mygenomes show "Microarray Singlets"` lists every singlet file with its
tester.

## Outputs and measurements

When a command's main input (its BAM/CRAM, FASTQ, VCF or microarray file)
belongs to a genome entry, its outputs go to the entry's folder, unless
`output_directory` is set in `config.toml` or you give `--outdir`. Inputs
outside the library keep the usual `WGSEv6/` folder beside them. Microarray
Singlets keep it too, so the singlets list holds only the testers' raw data.

After each successful run, outputs written outside the entry's folder (with
`--outdir`, say) are added to the entry's catalog as generated files. Files in
the entry's folder belong to it already. Run records (`manifests/`) and index
files are not listed.

`info` keeps its top-level figures with the file it measured: mean depth,
mapped reads (millions), gigabases, read length, paired, sequencer, reference
model and sex (`info chip`: probes, no-calls, chip). `mygenomes show` lists
them under each file's `stats`. `mygenomes list` gives each entry the depth
and, when no sex is recorded, the sex `info` measured, both from its default
alignment.

## Changing and removing

- `mygenomes set ID --name ... --sample-id ... --first-tested 2021 --sex
  female` changes an entry's facts.
- `mygenomes set ID --primary FILE` picks the alignment, VCF or FASTQ that
  `--genome ID` uses. On import, the largest complete lab file of each kind
  is chosen; partial VCFs (chrY, CNV, SV) are not.
- `mygenomes set ID --lab FILE ...` or `--generated FILE ...` marks files
  as the lab's originals or as made from them, when the import guessed
  wrong. A file the entry's folder holds is catalogued as it is marked.
- `mygenomes remove ID --file FILE ...` stops listing files. Nothing is
  deleted.
- With `"Microarray Singlets"` as the ID, `--file`, `--lab` and
  `--generated` change each file in its own tester's entry.
- `mygenomes remove ID` removes an entry's catalog. If its folder holds
  outputs, add `--delete-outputs` to delete them too. An entry folder that
  holds lab files (an older `--genome` folder) is never deleted.

Lab files are never deleted by any `mygenomes` command.

## Migrating saved manifests

`wgsextract mygenomes migrate [PATH ...]` rewrites retired command and HTTP
operation names in existing result manifests, personal reports, saved job
records, last-run records and matching `wgsextract.cohort/1` SHA-256 bindings
in place. Automatic startup migration covers configured library, output,
workspace and allowed folders, so pass extra `PATH` arguments when you keep
older `WGSEv6/` output folders or cohort documents elsewhere. The command is
idempotent and skips the server jobs folder while a server holds its lock.

## In the app

**My Genomes** is the first page in the sidebar. Its table lists the
library as `mygenomes list` does, with the kinds of file each entry holds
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
are listed as `mygenomes show` does, with the depth and reads `info`
measured. In the list, **Use by default** makes a file the one `--genome` uses. Check files by the box at the left of each (the box in the
heading checks all the files shown) and act on them with the buttons below
the list: **Remove** stops listing them, nothing is deleted; **Mark
Generated** and **Mark Lab** say whether they are the lab's originals; and
**Close** hides the entry's files.

**Add Library Entry** scans a folder and lists what it proposes under
**Proposed Entries**, as `mygenomes scan` does. **Add** on a row adds just
that proposal (`add --only`). Check proposals by the box at the left of each
(the box in the heading checks them all) and act on them with the buttons
below the list: **Add Selected** adds them, and
**Remove from Proposed** takes them off the list without touching their
files; a later scan that no longer finds them forgets they were removed.
