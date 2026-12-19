"""Concept pages for 'wgsextract help <topic>'.

Each body is plain text wrapped at 78 columns. Indented lines that start with
"wgsextract " are runnable examples; tests/test_cli_help.py checks that they
parse and that no topic shares a name with a command.
"""

from dataclasses import dataclass

from wgsextract_cli.core.settings_schema import Settings

_DIPLOID_DEPTH = Settings().qc_min_diploid_depth
_HAPLOID_DEPTH = Settings().qc_min_haploid_depth


@dataclass(frozen=True)
class HelpTopic:
    summary: str
    body: str


HELP_TOPICS: dict[str, HelpTopic] = {
    "references": HelpTopic(
        "Reference genomes: what they are, where they come from.",
        """\
A reference genome is the sequence your reads were mapped against. Most
commands need the one your BAM/CRAM was made with, and a CRAM can't be read
without it. Its version is the build ('wgsextract help builds').

You rarely need to name it. --ref takes a FASTA file or a folder; without
--ref, the 'ref' setting in config.toml is used, then the reference library
(the 'reflib' setting). WGS Extract picks the FASTA whose sequence dictionary
matches the BAM/CRAM header, so a library can hold several builds.

If a reference file is online-only, make it available on this device first.
To let the cloud provider download it in one CLI run, pass --allow-online-only
PATH for each exact file you approve. A FASTA and its indexes are separate.

Set up the reference library once, then check a FASTA if a command complains:
  wgsextract ref list
  wgsextract ref get hs38
  wgsextract data get bootstrap
  wgsextract ref check --ref hs38.fa
""",
    ),
    "builds": HelpTopic(
        "Genome builds (build 37, build 38, T2T) and moving between them.",
        """\
A build is a version of the human reference genome. The same position has
different coordinates in different builds, so a BAM/CRAM, its reference and
any VCF or annotation used with it must all be the same build.
  Build 37  older coordinates (GRCh37 and hg19 differ in naming and MT)
  Build 38  current standard (GRCh38 and hg38 differ in naming and decoys)
  T2T       CHM13, the first complete, gap-free human genome

'inspect' reports a file's build. To move a BAM/CRAM to another build, re-map
its reads with 'reads realign' (--ref names the build to move to):
  wgsextract inspect --input sample.cram
  wgsextract reads realign --input sample_hg19.bam --ref hs38.fa
""",
    ),
    "mygenomes-library": HelpTopic(
        "Keep each person's files in a folder; select it with --genome.",
        """\
The My Genomes library (config.toml mygenomes_library, formerly
dataset_library; default: mygenomes/ in the users workspace, ~/wgs-extract)
holds one subfolder per person or sample. The subfolder name (or a nested
path such as 'family/joe') is the genome ID. With --genome ID, commands
find their inputs in that folder and write their outputs there unless
--outdir is given. If the folder holds several BAM/CRAM files, VCFs or
FASTQ sets, the command stops rather than guessing: name the files to use
in the genome-config.toml it creates in the folder.
  wgsextract inspect --genome joe
  wgsextract microarray make --genome joe --formats 23andme_v5

'library examples --download' puts public example datasets in the library, and
'library examples --test-genome --install' a small hg19 one to try commands on
(--genome wgsextract-benchmark-hg19-mini).
Reference genomes never go there: they live in reference_genome_library
(default: the genomes/ folder beside the reference/ library).
""",
    ),
    "coverage": HelpTopic(
        "Coverage and depth, and the low-depth warnings.",
        f"""\
Depth is how many reads cover a position: "30x" means 30 reads per base on
average. Breadth is the share of the genome, less its N gaps, covered at all.
Low depth means more missing and wrong genotypes, so commands warn below
{_DIPLOID_DEPTH:g}x on autosomes and {_HAPLOID_DEPTH:g}x on chrY and mtDNA (the
qc_min_diploid_depth and qc_min_haploid_depth settings; --qc-min-depth for one
run).
  wgsextract qc coverage --quick --input sample.cram
  wgsextract qc coverage --input sample.cram

--quick is a sampled estimate; without it, qc coverage reads the whole file.
""",
    ),
    "storage": HelpTopic(
        "SSD working copies.",
        """\
Working copies keep the original paths in results and never change the
originals. Set [storage] in config.toml or override it for one run:

  --working-copies auto|always|never
  --working-copy-dir DIRECTORY       parent directory on a separate local SSD
  --working-copy-max-size GIB        cache size cap
  --working-copy-idle-hours HOURS    retention after the last job releases it

Auto can copy from a known slow volume for concurrent-region or multi-pass
reads of the full input, if the SSD has room for the copy, the job and
headroom. Sampled and single-pass readers use the original in auto.
Always opts into copying for supported readers; never bypasses the cache.
  wgsextract call small --input sample.bam --working-copies always

The local server lists copies at GET /v1/working-copies and removes an idle
copy with DELETE /v1/working-copies/{id}.
""",
    ),
    "exit-codes": HelpTopic(
        "What wgsextract's exit codes mean.",
        """\
  0       success
  1       the command failed; the error says why
  2       usage error: an unknown command or option, or a bad value; nothing
          ran ('Did you mean ...?' suggests a fix)
  3       a missing prerequisite was identified (tool, environment,
          reference genome or public data). Some missing data still cause
          exit 1. Use 'wgsextract tools needs --check' to check requirements.
  128+N   stopped by signal N (130 is Ctrl-C)

With --json, the result document's exit_code and error.kind say the same
('wgsextract help manifests').
""",
    ),
    "manifests": HelpTopic(
        "The result manifest each run writes, and --json.",
        """\
A command that writes files also writes <output>.manifest.json beside them:
the inputs and outputs (path, size, fingerprint), headline metrics such as
the haplogroup or depth, warnings, the command line and tool versions. Its
schema is wgsextract.result/1. Read it instead of parsing log text or
guessing file names.

--json prints the same document on stdout instead of the human-readable
result, for every command; logs stay on stderr.
  wgsextract inspect --input sample.cram --json

docs/result-manifest.md describes every field and warning code.
""",
    ),
    "privacy": HelpTopic(
        "Your genome is identifying: what stays local and sharing.",
        """\
Whole-genome data identifies you and your relatives. WGS Extract runs on
your computer and uploads nothing; only downloads (references, annotation
data, example genomes) use the network. Even small derived files, such as a
23andMe-style file or a filtered VCF, identify you, and logs can name your
files and samples.

Back up the original BAM/CRAM/FASTQ files and record checksums. Before
sharing, prefer the smallest file that answers the question, and check what
the service does with it. 'report-issue' drafts a bug report with personal
details removed, for you to review before sending.
  wgsextract sign create results/
""",
    ),
    "scripting": HelpTopic(
        "Use wgsextract from scripts and AI agents.",
        """\
'help --all --json' is a compact index: path, summary, tier and key flags
(schema wgsextract.help-index/1). Navigate index -> command:
'help <command> --json' gives full options, examples and outputs
(schema wgsextract.help/1). Use '--all --json --full' for the complete dump.
Key flags are discovery hints, not a complete invocation. The
commands of the typed Python API also carry a JSON Schema of their
parameters ("input_schema"; "x-cli-flag" names each flag and
"x-cli-positional" each positional argument). "tools" are the
external tools a command checks for ('wgsextract tools check' shows which
are installed) and "runtime" is instant, seconds, minutes, hours or
download (on a 30x genome unless "runtime_text" says otherwise). New fields may
appear under the same schema, so ignore keys you don't know; a renamed or
removed field gets a new schema version.
  wgsextract help --all --json
  wgsextract help microarray make --json

--json on any command prints only the result document on stdout
('wgsextract help manifests'); logs go to stderr. Without a terminal, or
with NO_COLOR, output has no colour, and 'Next:' hints appear only on a
terminal. --quiet hides informational logs. Exit codes are stable
('wgsextract help exit-codes'). A mistyped command or option exits 2 with a
suggestion. Python callers can use the typed API:
https://wgse.bio/wgsextract-cli/api.html
""",
    ),
}
