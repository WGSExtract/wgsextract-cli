"""Help entries for ``library``."""

from . import _PACBIO_TAG, _STARTER_EXAMPLE, _h

ENTRIES = {
    "library list": _h(
        "Prints the library's entries and Microarray Singlets; writes no files.",
        "wgsextract library list --json",
    ),
    "library show": _h(
        "Prints an entry's files; writes no files.",
        'wgsextract library show "Joe Bloggs"',
    ),
    "library scan": _h(
        "Prints a plan for 'library import'; writes no files.",
        "wgsextract library scan ~/DNA --json",
    ),
    "library import": _h(
        "Creates or updates genome-config.toml in each added entry's folder.",
        "wgsextract library import plan.json",
    ),
    "library add": _h(
        "Creates or updates genome-config.toml in each added entry's folder.",
        "wgsextract library add ~/DNA/Joe",
        'wgsextract library add extra.vcf.gz --entry "Joe Bloggs"',
    ),
    "library remove": _h(
        "Updates or deletes the entry's catalog; lab files are never deleted.",
        'wgsextract library remove "Joe Bloggs" --file extra.vcf.gz',
    ),
    "library set": _h(
        "Updates genome-config.toml (and wgsextract.sample.toml for --sex).",
        'wgsextract library set "Joe Bloggs" --sex Male --first-tested 2021',
    ),
    "library migrate": _h(
        "Rewrites retired command names in manifests and job records in place.",
        "wgsextract library migrate",
    ),
    "library facts": _h(
        "Prints overrides, detected facts and indexed results; writes no files.",
        "wgsextract library facts --genome HG002",
        "wgsextract library facts --input sample.cram --json",
    ),
    "library facts set": _h(
        "wgsextract.sample.toml in the sample folder (the --genome folder, "
        "else --workspace, else --input's folder).",
        "wgsextract library facts set --genome HG002 --sex Female",
        "wgsextract library facts set --input sample.cram --platform ont",
        "wgsextract library facts set --input ~/Downloads/mom.bam --sex Female",
    ),
    "library facts unset": _h(
        "wgsextract.sample.toml in the sample folder.",
        "wgsextract library facts unset --genome HG002 --sex",
        "wgsextract library facts unset --input sample.cram --platform",
    ),
    "library facts detect-sex": _h(
        "Prints detected sex and prints JSON with --json; writes no files to "
        "input or sample folders.",
        "wgsextract library facts detect-sex --input sample.cram",
        "wgsextract library facts detect-sex --input microarray.txt --raw --json",
    ),
    "library examples": _h(
        "Without --download or --test-genome, prints the curated example "
        "catalog and writes no files. With --download, downloads into "
        "<mygenomes_library>/test-1000genomes/<example id>/ with a genome "
        "config. With --test-genome, reports, installs (--install) or deletes "
        "(--delete) wgsextract-benchmark-hg19-mini/ in the library.",
        "wgsextract library examples",
        f"wgsextract library examples --tag {_PACBIO_TAG}",
        f"wgsextract library examples --download {_STARTER_EXAMPLE}",
        f"wgsextract library examples --download {_STARTER_EXAMPLE} --dry-run",
        "wgsextract library examples --test-genome --install",
        "wgsextract --json library examples --test-genome",
    ),
}
