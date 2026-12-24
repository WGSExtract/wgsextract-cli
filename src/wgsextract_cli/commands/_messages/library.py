"""Messages for the library commands."""

CLI_HELP = {
    "cmd_library": "Catalog each tester's lab results, sample facts and curated example datasets.",
    "cmd_library-list": "List entries with their files, size and result kinds.",
    "cmd_library-show": "Show an entry's files.",
    "cmd_library-scan": "Propose entries for lab result folders.",
    "cmd_library-import": "Add what a scan plan proposes.",
    "cmd_library-add": "Add results or an empty entry.",
    "cmd_library-remove": "Remove an entry or some of its files.",
    "cmd_library-set": "Change an entry's details.",
    "cmd_library-migrate": "Migrate retired command names in manifests and job records.",
    "cmd_library-facts": "Show, set or clear sample facts that commands use.",
    "cmd_library-facts-show": "Show recorded sample facts (sex, sequencing platform, build, depth) and overrides in wgsextract.sample.toml.",
    "cmd_library-facts-set": "Set an override (--sex, --platform) that commands use instead of what they detect: a sex for the whole genome folder, else for --input alone. Commands warn when the reads disagree.",
    "cmd_library-facts-unset": "Remove an override so commands detect that fact again: the folder-wide one and, with --input, that file's own.",
    "cmd_library-facts-detect-sex": "Detect sample sex quickly from an indexed BAM/CRAM, indexed single-sample VCF, microarray raw file or consensus FASTA without building indexes or overriding declarations.",
    "cmd_library-examples": "List, download or remove public example datasets.",
    "cmd_library-examples-list": "List curated 1000 Genomes example datasets, or report the small hg19 benchmark test genome (--test-genome).",
    "cmd_library-examples-get": "Download curated 1000 Genomes example datasets, or the small hg19 benchmark test genome (--test-genome, 84 MB).",
    "cmd_library-examples-remove": "Remove the small hg19 benchmark test genome and its download.",
}
