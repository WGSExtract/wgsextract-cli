"""What each runnable command needs, and how long it typically takes.

Each command's ``--help``, ``wgsextract help <command> --json`` and
the published command reference show this. ``tools`` are the external tools every
documented run needs; ``optional`` are those only some options or inputs use
(an alternative caller or aligner, a VCF instead of a BAM, a download, or a
faster tool used when installed). Names are those ``wgsextract tools check``
reports on (core/tool_catalog.py), plus docker and ssh-keygen.

tests/test_command_needs.py keeps the two in step with the code by following
each handler's calls: ``tools`` are those it checks for with
``verify_dependencies``, ``env_tool``, ``pixi_env_tool`` or
``require_native_tool`` on every run, plus samtools when the examples give
the BAM/CRAM ``--input`` the CLI checks first; every other tool it checks,
probes for (``get_tool_path``, ``shutil.which``) or runs is ``optional``.

``runtime`` is a class, not a promise: for a 30x whole genome (about 100 GB
of BAM or 15-20 GB of CRAM) on a typical 8-thread computer, unless ``scale``
(the suffix of ``runtime_text``) says what it depends on instead. Downloads
depend on the connection.

This catalog is self-contained static data so readiness, preflight and help
callers never pull in ``commands.registry`` or CLI registration modules.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

INSTANT = "instant"
SECONDS = "seconds"
MINUTES = "minutes"
HOURS = "hours"
DOWNLOAD = "download"

# Upper bounds in seconds, matched to core/warnings.py's EXPECTED_TIME.
RUNTIME_LIMITS = {INSTANT: 5, SECONDS: 60, MINUTES: 3600}
RUNTIMES = (INSTANT, SECONDS, MINUTES, HOURS, DOWNLOAD)
GENOME = " on a 30x genome"
REFERENCE = ", once per reference"


@dataclass(frozen=True)
class CommandNeeds:
    runtime: str
    tools: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    scale: str = GENOME

    @property
    def runtime_text(self) -> str:
        if self.runtime == DOWNLOAD:
            return "depends on download speed"
        if self.runtime == INSTANT:
            return INSTANT
        return self.runtime + self.scale

    @property
    def tools_text(self) -> str:
        """'bcftools, tabix; depending on options and inputs, also: delly, sniffles'."""
        text = ", ".join(self.tools) or "no external tools"
        if self.optional:
            text += "; depending on options and inputs, also: " + ", ".join(
                self.optional
            )
        return text


def _n(
    runtime: str, *tools: str, optional: str = "", scale: str = GENOME
) -> CommandNeeds:
    return CommandNeeds(runtime, tools, tuple(optional.split()), scale)


_SAM = ("samtools",)
_VCF = ("bcftools", "tabix")
_CALL = ("bcftools", "samtools", "tabix")
_SMALL = " for small inputs"

COMMAND_NEEDS: Mapping[str, CommandNeeds] = MappingProxyType(
    {
        "help": CommandNeeds(INSTANT),
        "config": CommandNeeds(INSTANT),
        # info
        "info": _n(SECONDS, *_SAM, optional="bcftools"),
        "info calculate-coverage": _n(MINUTES, *_SAM, optional="bcftools"),
        "info coverage-sample": _n(MINUTES, *_SAM, optional="bcftools"),
        "info chip": _n(SECONDS, optional="samtools", scale=" for a raw-data file"),
        # tools
        "tools check": _n(SECONDS, scale=""),
        "tools list": _n(SECONDS, scale=""),
        "tools ready": _n(SECONDS, scale=""),
        "tools needs": _n(SECONDS, optional="bcftools tabix", scale=""),
        "tools install": _n(DOWNLOAD, optional="java java17"),
        "tools remove": _n(SECONDS, scale=""),
        "tools model clair3-onnx": _n(MINUTES, scale=""),
        # example-genome
        "example-genome list": _n(INSTANT),
        "example-genome download": _n(DOWNLOAD),
        # bam
        "bam to-cram": _n(MINUTES, *_SAM, optional="bcftools"),
        "bam to-bam": _n(HOURS, *_SAM, optional="bcftools sambamba"),
        "bam unalign": _n(HOURS, *_SAM, optional="bcftools"),
        "bam identify": _n(SECONDS, *_SAM, optional="bcftools", scale=""),
        "bam to-ubam": _n(HOURS, *_SAM, optional="bcftools"),
        # fastq
        "fastq info": _n(SECONDS, scale=" for a sample's FASTQs"),
        "fastq merge": _n(HOURS, "bgzip"),
        # dev
        "dev fake-data": _n(
            SECONDS,
            "bcftools",
            "bgzip",
            "samtools",
            "tabix",
            optional="sambamba",
            scale=_SMALL,
        ),
        "dev benchmark": _n(
            HOURS,
            optional="bcftools bgzip samtools tabix",
            scale=" for the full suite",
        ),
        # extract
        "extract hirisplex-s": _n(SECONDS, optional="bcftools bgzip samtools tabix"),
        "extract region": _n(HOURS, *_SAM, optional="bcftools bgzip tabix"),
        # microarray
        "microarray": _n(MINUTES, "bcftools", "bgzip", "samtools", "tabix"),
        "microarray compare": _n(SECONDS, scale=" for two raw-data files"),
        "microarray merge": _n(SECONDS, scale=" for 2-10 raw-data files"),
        "microarray liftover": _n(SECONDS, scale=" for one raw-data file"),
        # raw
        "raw info": _n(SECONDS, scale=" (minutes with --detailed on whole genomes)"),
        "raw compare": _n(SECONDS, scale=" (minutes for two whole-genome .dfna files)"),
        "raw phase": _n(MINUTES, "bgzip", "samtools"),
        # lineage
        "lineage y": _n(MINUTES, "bcftools", "samtools"),
        "lineage y-private": _n(MINUTES, "bcftools", "bgzip", "samtools", "tabix"),
        "lineage y-str": _n(MINUTES, *_SAM, optional="bcftools"),
        "lineage mt": _n(
            MINUTES,
            "bcftools",
            "haplogrep3",
            "java",
            "samtools",
            optional="haplocheck tabix",
        ),
        # ancestry
        "ancestry admixture": _n(MINUTES, "samtools", optional="bcftools"),
        "ancestry relate": _n(
            MINUTES, "bcftools", "samtools", "somalier", optional="bgzip tabix"
        ),
        "ancestry roh": _n(MINUTES, "bcftools", "bgzip", "tabix"),
        # health
        "health acmg": _n(
            MINUTES, "bcftools", "bgzip", "tabix", "fastvep", optional="samtools"
        ),
        "health pgx": _n(
            MINUTES, "bcftools", "pharmcat", "samtools", "tabix", optional="bgzip"
        ),
        "health callability": _n(SECONDS, "bcftools"),
        "health cyp2d6": _n(
            MINUTES, "cyrius", "minimap2", "samtools", optional="bcftools"
        ),
        "health paralogs": _n(
            MINUTES, "samtools", optional="paraphase minimap2 bcftools"
        ),
        "health smn": _n(MINUTES, "smn_caller.py", "samtools", optional="bcftools"),
        "health target-cnv": _n(SECONDS, "samtools", optional="bcftools"),
        "health hla": _n(
            MINUTES, "run-t1k", "samtools", "t1k-build.pl", optional="bcftools"
        ),
        "health repeats": _n(
            MINUTES,
            "samtools",
            optional="ExpansionHunter LongTR strkit bcftools",
        ),
        "health pgs": _n(MINUTES, "bcftools", optional="plink2"),
        "health panel bed": _n(INSTANT),
        "health panel check": _n(INSTANT),
        "health panel audit": _n(SECONDS, "bcftools"),
        # call
        "call phase": _n(
            HOURS, "bcftools", "samtools", "tabix", optional="longphase whatshap"
        ),
        "call impute": _n(
            HOURS,
            "bcftools",
            "bgzip",
            "samtools",
            "tabix",
            optional="GLIMPSE2_ligate GLIMPSE2_phase",
        ),  # fmt: skip
        "call sv": _n(HOURS, *_CALL, "bgzip", optional="delly pbsv sambamba sniffles"),
        "call cnv": _n(HOURS, "bcftools", "bgzip", "delly", "samtools", "tabix"),
        "call small": _n(
            HOURS,
            "samtools",
            "tabix",
            optional="bcftools bgzip docker freebayes gatk rgatk run_clair3.sh run_deepvariant sambamba wgse-clair3 wgse-deepvariant",
        ),
        "call all": _n(HOURS, *_CALL, optional="bgzip delly pbsv sambamba sniffles"),
        "call y": _n(
            MINUTES, "bcftools", "bgzip", "samtools", "tabix", optional="sambamba"
        ),
        "call mt": _n(MINUTES, *_CALL, optional="sambamba"),
        # consensus
        "consensus apply": _n(MINUTES, "bcftools", "bgzip", "samtools", "tabix"),
        "consensus to-gvcf": _n(MINUTES, "bgzip", "samtools", "tabix"),
        "consensus dfasta": _n(
            MINUTES,
            "bcftools",
            "bgzip",
            "samtools",
            "tabix",
            optional="delly",
            scale=" from a gVCF (hours from a BAM/CRAM)",
        ),
        "consensus mt": _n(MINUTES, *_CALL, optional="sambamba"),
        # annotate
        "annotate chain": _n(MINUTES, *_VCF, optional="bgzip samtools vep vep-rs"),
        "annotate alphamissense": _n(MINUTES, *_VCF, optional="bgzip samtools"),
        "annotate spliceai": _n(MINUTES, *_VCF, optional="bgzip samtools"),
        "annotate gerp": _n(MINUTES, "bcftools", "bgzip", "tabix", optional="samtools"),
        "annotate cadd": _n(MINUTES, *_VCF, optional="bgzip samtools"),
        "annotate phylop": _n(
            MINUTES, "bcftools", "bgzip", "tabix", optional="samtools"
        ),
        "annotate gtex": _n(MINUTES, "bcftools", optional="samtools"),
        "annotate regulatory": _n(MINUTES, *_VCF, "bgzip", optional="samtools"),
        "annotate pharmgkb": _n(MINUTES, *_VCF, optional="bgzip samtools"),
        "annotate gnomad-sv": _n(
            MINUTES, "bcftools", "bgzip", "tabix", optional="samtools"
        ),
        "annotate gnomad": _n(MINUTES, *_VCF, optional="bgzip samtools"),
        "annotate revel": _n(MINUTES, *_VCF, optional="bgzip samtools"),
        "annotate clinvar": _n(MINUTES, *_VCF, optional="bgzip samtools"),
        "annotate custom": _n(MINUTES, *_VCF, optional="bgzip samtools"),
        "annotate vep": _n(
            MINUTES, "bcftools", "tabix", "vep-rs", optional="samtools vep"
        ),
        # vcf
        "vcf info": _n(SECONDS, "bcftools", optional="htsfile samtools tabix"),
        "vcf index": _n(SECONDS, "bcftools"),
        "vcf unindex": _n(SECONDS),
        "vcf compress": _n(MINUTES, "bcftools", "bgzip", optional="tabix"),
        "vcf sort": _n(MINUTES, "bcftools", "tabix"),
        "vcf gvcf-to-vcf": _n(MINUTES, "bcftools", "tabix"),
        "vcf merge": _n(MINUTES, "bcftools", "tabix", optional="bgzip"),
        "vcf filter": _n(MINUTES, *_VCF, optional="bgzip samtools"),
        "vcf export": _n(MINUTES, "bcftools", optional="bgzip tabix"),
        "vcf compare": _n(MINUTES, "bcftools", optional="samtools tabix"),
        "vcf repair": _n(MINUTES, *_VCF),
        "vcf trio": _n(MINUTES, *_CALL, optional="bgzip"),
        "vcf clair3-onnx": _n(MINUTES, scale=" per tensor file"),
        # cohort
        "cohort export-beacon": _n(MINUTES, "bcftools"),
        "cohort export-burden": _n(MINUTES, "bcftools"),
        "cohort summarize": _n(MINUTES, "bcftools"),
        # qc
        "qc fastp": _n(MINUTES, "fastp"),
        "qc fastqc": _n(HOURS, "fastqc", optional="bcftools multiqc"),
        "qc multiqc": _n(SECONDS, "multiqc", optional="bcftools fastqc", scale=""),
        "qc multiqc-metrics": _n(SECONDS, scale=""),
        "qc vcf": _n(
            MINUTES,
            "bcftools",
            optional="bgzip discvrseq granite java17 samtools tabix",
        ),
        "qc contamination": _n(
            MINUTES, "samtools", "verifybamid2", optional="bcftools"
        ),
        # ref
        "ref download": _n(DOWNLOAD),
        "ref index": _n(HOURS, *_SAM, optional="bwa bwa-mem2", scale=REFERENCE),
        "ref count-ns": _n(MINUTES, scale=REFERENCE),
        "ref dense-sa": _n(MINUTES, scale=REFERENCE),
        "ref verify": _n(MINUTES, *_SAM, scale=REFERENCE),
        "ref library": _n(
            DOWNLOAD, "bcftools", "bgzip", "htsfile", "samtools", "tabix"
        ),
        "ref status": _n(SECONDS, optional="tabix", scale=""),
        "ref recheck": _n(SECONDS, scale=""),
        "ref test-genome": _n(DOWNLOAD),
        "ref bootstrap": _n(DOWNLOAD),
        "ref aadr": _n(DOWNLOAD),
        "ref acmg-data": _n(DOWNLOAD, "bcftools", "bgzip", "fastvep", "tabix"),
        "ref somalier": _n(DOWNLOAD),
        "ref ancestry": _n(DOWNLOAD),
        "ref yleaf": _n(DOWNLOAD),
        "ref haplogrep": _n(DOWNLOAD),
        "ref gnomad-sv": _n(DOWNLOAD, "bcftools", "bgzip", "tabix"),
        "ref imputation": _n(
            DOWNLOAD,
            "bcftools",
            "GLIMPSE2_chunk",
            "GLIMPSE2_phase",
            "GLIMPSE2_split_reference",
            "tabix",
        ),  # fmt: skip
        "ref ybrowse": _n(DOWNLOAD, "bgzip", "tabix", optional="bcftools samtools"),
        "ref microarray-targets": _n(MINUTES),
        "ref gene-map": _n(DOWNLOAD, optional="bgzip tabix"),
        "ref cytobands": _n(DOWNLOAD),
        "ref regulatory": _n(DOWNLOAD, optional="bgzip tabix"),
        "ref gtex": _n(DOWNLOAD),
        "ref clinvar": _n(DOWNLOAD, optional="bgzip tabix"),
        "ref dbsnp": _n(DOWNLOAD, optional="bgzip tabix"),
        "ref revel": _n(DOWNLOAD, optional="bgzip tabix"),
        "ref phylop": _n(DOWNLOAD),
        "ref gnomad": _n(DOWNLOAD, optional="bcftools bgzip tabix"),
        "ref spliceai": _n(DOWNLOAD, optional="bgzip tabix"),
        "ref alphamissense": _n(DOWNLOAD, optional="bgzip tabix"),
        "ref pharmgkb": _n(DOWNLOAD, optional="bgzip tabix"),
        "ref cadd": _n(DOWNLOAD),
        "ref gerp": _n(DOWNLOAD),
        # reads
        "reads align": _n(
            HOURS,
            *_SAM,
            optional="bcftools bonefish bwa bwa-mem2 bwa-mem3 gatk minimap2 pbmm2 rgatk sambamba samblaster",
        ),
        "reads realign": _n(
            HOURS,
            *_SAM,
            optional=(
                "bcftools bgzip bonefish bwa bwa-mem2 bwa-mem3 gatk minimap2 pbmm2 rgatk sambamba samblaster"
            ),
        ),
        "reads basecall": _n(
            HOURS, "dorado", "samtools", scale=" for a MinION flow cell on a GPU"
        ),
        "reads sort": _n(HOURS, *_SAM, optional="bcftools sambamba"),
        "reads unsort": _n(HOURS, *_SAM, optional="bcftools"),
        "reads index": _n(MINUTES, *_SAM, optional="bcftools sambamba"),
        "reads unindex": _n(INSTANT, *_SAM),
        "reads merge": _n(HOURS, *_SAM, optional="bcftools"),
        "reads split": _n(HOURS, "bgzip"),
        "reads subset": _n(MINUTES, *_SAM, optional="bcftools sambamba"),
        "reads extract": _n(MINUTES, *_SAM, optional="bcftools sambamba"),
        "reads repair": _n(MINUTES, *_SAM, optional="bcftools"),
        "reads archive": _n(MINUTES),
        "reads restore": _n(MINUTES),
        # pet-align
        "pet-align": _n(
            HOURS,
            "bcftools",
            "bwa",
            "samtools",
            optional="bwa-mem2 sambamba samblaster",
        ),
        # vep
        # Minutes with vep-rs, the default; hours with Ensembl VEP.
        "vep download": _n(DOWNLOAD, "samtools", "vep-cache-builder", optional="tar"),
        "vep verify": _n(SECONDS, scale=""),
        "vep delete": _n(SECONDS, scale=""),
        # workflow
        "workflow run": _n(HOURS, *_CALL, optional="bgzip"),
        "workflow batch": _n(INSTANT),
        # sample
        "sample show": _n(INSTANT),
        "sample set": _n(INSTANT),
        "sample unset": _n(INSTANT),
        "sample detect-sex": _n(
            SECONDS, optional="samtools bcftools", scale=" on an indexed file"
        ),
        # mygenomes
        "mygenomes list": _n(INSTANT),
        "mygenomes show": _n(INSTANT),
        "mygenomes scan": _n(INSTANT),
        "mygenomes import": _n(INSTANT),
        "mygenomes add": _n(INSTANT),
        "mygenomes remove": _n(INSTANT),
        "mygenomes set": _n(INSTANT),
        "mygenomes migrate": _n(INSTANT),
        # sign
        "sign create": _n(
            MINUTES, optional="ssh-keygen", scale=" for genome-sized files"
        ),
        "sign verify": _n(
            MINUTES, optional="ssh-keygen", scale=" for genome-sized files"
        ),
        # methylation
        "methylation pileup": _n(
            HOURS, "modkit", "samtools", "tabix", optional="bcftools"
        ),
        "methylation regions": _n(MINUTES, "samtools", optional="modkit"),
        # report
        "report make": _n(SECONDS, scale=" from existing results"),
        "report diff": _n(INSTANT),
        # lookup
        "lookup variant": _n(
            SECONDS, optional="bcftools", scale=" from existing results"
        ),
        "lookup gene": _n(
            SECONDS, *_SAM, optional="bcftools tabix", scale=" for a gene"
        ),
        # report-issue
        "report-issue": _n(SECONDS, scale=""),
        # serve
        "serve": _n(SECONDS, scale=" to start; runs until stopped"),
    }
)


def tool_users() -> dict[str, list[str]]:
    """Each tool's commands: those whose runs need it or may use it, so the
    desktop app can tell which tools only its Advanced mode's commands use."""
    users: dict[str, list[str]] = {}
    for path, needs in COMMAND_NEEDS.items():
        for tool in dict.fromkeys(needs.tools + needs.optional):
            users.setdefault(tool, []).append(path)
    return users
