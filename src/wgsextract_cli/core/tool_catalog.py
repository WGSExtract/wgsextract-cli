"""The external tools the CLI uses, and where Pixi provides them."""

import functools
import platform
import sys
from collections.abc import Callable

MANDATORY_TOOLS = [
    "samtools",
    "bcftools",
    "tabix",
    "bgzip",
    "bwa",
    "python3",
    "tar",
]


OPTIONAL_TOOLS = [
    "bwa-mem2",
    "bwa-mem3",
    "minimap2",
    "bonefish",
    "pbmm2",
    "pbsv",
    "sniffles",
    "sambamba",
    "samblaster",
    "fastp",
    "fastqc",
    "multiqc",
    "delly",
    "cnvpytor",
    "spectre",
    "mosdepth",
    "freebayes",
    "vep",
    "vep-rs",
    "vep-cache-builder",
    "fastvep",
    "gatk",
    "rgatk",
    "run_deepvariant",
    "wgse-deepvariant",
    "run_clair3.sh",
    "modkit",
    "verifybamid2",
    "somalier",
    "plink2",
    "whatshap",
    "longphase",
    "GLIMPSE2_phase",
    "GLIMPSE2_ligate",
    "GLIMPSE2_chunk",
    "GLIMPSE2_split_reference",
    "curl",
    "java",
    "haplogrep3",
    "haplocheck",
    "htsfile",
    "pharmcat_python",
    "cyrius",
    "paraphase",
    "smn_caller.py",
    "fastq-extractor",
    "genotyper",
    "analyzer",
    "ExpansionHunter",
    "LongTR",
    "strkit",
    "dorado",
    "java17",
    "discvrseq",
    "granite",
]

RGATK_EXPERIMENTAL = (
    "rgatk is Experimental. WGS Extract has not yet verified that its whole-genome "
    "results match Java GATK."
)

# Optional tools users install themselves (no Pixi environment): how to.
INSTALL_HINTS = {
    "bonefish": "Install with 'wgsextract tools get bonefish' (Linux x64/ARM64 "
    "and Apple Silicon Macs), or download bonefish 0.5.2 or later from "
    "https://github.com/DylanCosto/bonefish/releases/tag/v0.5.2 and put it on PATH, "
    "or use --aligner minimap2.",
    "plink2": "Download PLINK 2 for your system from "
    "https://www.cog-genomics.org/plink/2.0/ and put plink2 on PATH. "
    "It is optional, used only by health pgs --plink2-check.",
    "dorado": "Dorado is ONT's basecaller, licensed under the Oxford Nanopore "
    "Technologies PLC. Public License Version 2.0 for research use only. "
    "On Linux x64 or ARM64, Apple silicon Macs and Windows x64, install it "
    "from the Tools page or with 'wgsextract tools get dorado "
    "--accept-license'. Elsewhere, download the release for your system from "
    "https://github.com/nanoporetech/dorado#installation, unpack it and put its "
    "bin folder on PATH, or set dorado_executable in config.toml (or pass "
    "basecall --dorado-path).",
    "wgse-deepvariant": "wgse-deepvariant (DeepVariant without Docker): on "
    "Linux `pixi install -e deepvariant` (NVIDIA driver) or the CPU-only "
    "linux-deepvariant package on PATH, on a Mac a macos-deepvariant release on "
    "PATH; set deepvariant_weights in config.toml. The package for Linux ARM64 "
    "or Windows x64 has not been released yet: build it from its recipe "
    "(native/deepvariant/README.md).",
    "java17": "Install Java 17 with 'wgsextract tools get java17' (or "
    "install OpenJDK 17 yourself and put it on PATH or set java17_executable "
    "in config.toml). Required by DISCVRSeq VariantQC.",
    "discvrseq": "Install with 'wgsextract tools get discvrseq' (or download "
    "DISCVRSeq.jar from https://github.com/BimberLab/DISCVRSeq/releases into "
    "jartools, set discvrseq_jar in config.toml, or pass qc vcf --engine variantqc "
    "--discvrseq-jar). Requires Java 17 (java17); optional, used by qc vcf --engine variantqc.",
    "granite": "Install with 'wgsextract tools get granite' (or install "
    "granite-suite from https://github.com/dbmi-bgm/granite with "
    "'pip install granite-suite' and put granite on PATH, or set "
    "granite_executable in config.toml / pass qc vcf --engine granite --granite-path). "
    "Optional, used by qc vcf --engine granite.",
    "rgatk": f"{RGATK_EXPERIMENTAL} This Java-free Rust tool implements the GATK/Picard "
    "tools WGS Extract uses (MarkDuplicates, HaplotypeCaller, GenotypeGVCFs), "
    "licensed under GPL-3.0-or-later. Install with 'wgsextract tools get "
    "rgatk', or download a release from https://github.com/teepean/rgatk/releases "
    "and put it on PATH or set rgatk_executable in config.toml.",
}
# What a tool still needs after its Pixi environment is installed.
PIXI_SETUP_HINTS = {
    "wgse-deepvariant": "then set deepvariant_weights in config.toml to its "
    "weights folder (native/deepvariant/README.md).",
}


def required_dependency_tools(include_python: bool = True) -> list[str]:
    """Return the centrally-defined required dependency tools."""
    if include_python:
        return list(MANDATORY_TOOLS)
    return [tool for tool in MANDATORY_TOOLS if tool != "python3"]


@functools.cache
def host_is_arm64() -> bool:
    """Whether the computer's CPU is ARM64, not this process's: x64 Python runs
    emulated on Windows ARM64, and under Rosetta on Apple silicon."""
    if sys.platform == "win32":
        from wgsextract_cli.core.windows_arm64 import (
            IMAGE_FILE_MACHINE_ARM64,
            windows_native_machine,
        )

        if (native := windows_native_machine()) is not None:
            return native == IMAGE_FILE_MACHINE_ARM64
    elif sys.platform == "darwin":
        from wgsextract_cli.core.native_host import _apple_silicon

        return _apple_silicon()
    return platform.machine().lower() in {"arm64", "aarch64"}


def host_architecture() -> str:
    """ "ARM64" or "x64": WGS Extract runs on 64-bit computers only."""
    return "ARM64" if host_is_arm64() else "x64"


def host_label() -> str:
    """This computer's OS and CPU as people say them: "Windows", "macOS on
    Apple silicon", "Linux ARM64". Never "win32": WGS Extract is 64-bit only."""
    arm = host_is_arm64()
    if sys.platform == "win32":
        return "Windows ARM64" if arm else "Windows"
    if sys.platform == "darwin":
        return "macOS on Apple silicon" if arm else "macOS on Intel"
    if sys.platform.startswith("linux"):
        return "Linux ARM64" if arm else "Linux x64"
    return f"{sys.platform} {platform.machine()}"


_BIOCONDA_ONLY = "Bioconda, its package source, builds it for Linux and macOS only"
_NEEDS_PYSAM = (
    "it needs pysam, the Python binding to htslib, which has no Windows build"
)
_GLIMPSE2 = "GLIMPSE2 is built for x64 computers and for Linux and macOS on ARM64"

# Why an optional tool has no build for some computers, shown after "isn't
# available on <computer>" in `tools list` and the GUI's Tools page.
UNAVAILABLE_WHY = {
    "bwa-mem3": f"{_BIOCONDA_ONLY}; bwa-mem2 aligns instead",
    "sambamba": "WGS Extract packages it for Linux x64 only; "
    "samtools handles BAM indexing and conversion elsewhere",
    "bonefish": "it has no native Windows release; run it under WSL, or align "
    "with minimap2",
    "cyrius": "the Cyrius Pixi environment does not provide it for this platform",
    "pharmcat_python": "the PharmCAT Pixi environment does not provide it for this platform",
    "smn_caller.py": _NEEDS_PYSAM,
    "paraphase": f"{_BIOCONDA_ONLY}, and {_NEEDS_PYSAM}",
    "whatshap": _NEEDS_PYSAM,
    "granite": "it loads pysam and pytabix (Python bindings to htslib) at "
    "startup, and neither has a Windows build, though its qcVCF doesn't use them",
    "longphase": "Bioconda builds it for Linux and Apple silicon Macs only",
    "fastq-extractor": _BIOCONDA_ONLY,
    "genotyper": _BIOCONDA_ONLY,
    "analyzer": _BIOCONDA_ONLY,
    "ExpansionHunter": _BIOCONDA_ONLY,
    "LongTR": _BIOCONDA_ONLY,
    "strkit": "its Rust extension is built for Linux and macOS only",
    "modkit": _BIOCONDA_ONLY,
    "verifybamid2": _BIOCONDA_ONLY,
    "somalier": _BIOCONDA_ONLY,
    "delly": _BIOCONDA_ONLY,
    "vep": _BIOCONDA_ONLY,
    "cnvpytor": _NEEDS_PYSAM,
    "spectre": _NEEDS_PYSAM,
    "mosdepth": _BIOCONDA_ONLY,
    "freebayes": _BIOCONDA_ONLY,
    "pbmm2": "PacBio publishes it on Bioconda for Linux x64 only",
    "pbsv": "PacBio publishes it on Bioconda for Linux x64 only",
    "sniffles": _BIOCONDA_ONLY,
    "run_clair3.sh": "Bioconda builds Clair3 2.0.5+ for Linux and Apple silicon "
    "Macs only",
    "run_deepvariant": "Google's DeepVariant image is x86-64 only; Linux ARM64 "
    "and Apple silicon Macs use WGS Extract's native wgse-deepvariant instead",
    "wgse-deepvariant": "DeepVariant builds only on Linux, so WGS Extract's "
    "native build is for Linux, Windows x64 and Apple silicon Macs",
    "GLIMPSE2_phase": _GLIMPSE2,
    "GLIMPSE2_ligate": _GLIMPSE2,
    "GLIMPSE2_chunk": _GLIMPSE2,
    "GLIMPSE2_split_reference": _GLIMPSE2,
}


def unavailable_message(tool: str) -> str:
    """Why ``tool`` isn't available on this computer, as a sentence."""
    why = UNAVAILABLE_WHY.get(tool)
    where = f"{tool} isn't available on {host_label()}"
    return f"{where}: {why}." if why else f"{where}."


# Optional tools the CLI only uses on some platforms (sys.platform prefixes).
PLATFORM_ONLY_TOOLS = {
    "bwa-mem2": ("linux", "darwin", "win32"),
    "bwa-mem3": ("linux", "darwin"),
    "bonefish": ("linux", "darwin"),
    "sambamba": ("linux",),
    "cyrius": ("linux", "darwin"),
    "paraphase": ("linux", "darwin"),
    "smn_caller.py": ("linux", "darwin"),
    "fastq-extractor": ("linux", "darwin"),
    "genotyper": ("linux", "darwin"),
    "analyzer": ("linux", "darwin"),
    "ExpansionHunter": ("linux", "darwin"),
    "LongTR": ("linux", "darwin"),
    "strkit": ("linux", "darwin"),
    "modkit": ("linux", "darwin"),
    "verifybamid2": ("linux", "darwin"),
    "somalier": ("linux", "darwin"),
    "whatshap": ("linux", "darwin"),
    "longphase": ("linux", "darwin"),
    "GLIMPSE2_phase": ("linux", "darwin", "win32"),
    "GLIMPSE2_ligate": ("linux", "darwin", "win32"),
    "GLIMPSE2_chunk": ("linux", "darwin", "win32"),
    "GLIMPSE2_split_reference": ("linux", "darwin", "win32"),
    "granite": ("linux", "darwin"),
    "cnvpytor": ("linux", "darwin"),
    "spectre": ("linux", "darwin"),
    "mosdepth": ("linux", "darwin"),
}


# Hosts (OS, CPU) with a Bioconda Clair3 2.0.5+ build.
CLAIR3_HOSTS = {("linux", "x86_64"), ("linux", "aarch64"), ("darwin", "arm64")}


def clair3_host_supported() -> bool:
    """Whether this OS and CPU can run Clair3 (`call small --caller clair3`, `tools check`)."""
    system = "linux" if sys.platform.startswith("linux") else sys.platform
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64"}.get(machine, machine)
    if system == "linux" and machine == "arm64":
        machine = "aarch64"
    return (system, machine) in CLAIR3_HOSTS


def imputation_host_supported() -> bool:
    """Hosts with the opt-in GLIMPSE2/Beagle environment."""
    system = "linux" if sys.platform.startswith("linux") else sys.platform
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        return system in {"linux", "darwin", "win32"}
    return system in {"linux", "darwin"} and machine in {"arm64", "aarch64"}


def _x86_deepvariant_host() -> bool:
    """Whether Google's run_deepvariant (x86-64) can be used: ARM64 hosts
    run the native image instead (`call small --caller deepvariant`, `tools check`)."""
    from wgsextract_cli.core.native_host import is_arm64_docker_host

    return not is_arm64_docker_host()


def _native_deepvariant_host() -> bool:
    """Whether wgse-deepvariant (Apple Silicon, Linux and Windows x64) can be used."""
    from wgsextract_cli.core.native_host import is_arm64_docker_host

    if is_arm64_docker_host():
        return True
    return (
        sys.platform.startswith("linux") or sys.platform == "win32"
    ) and platform.machine().lower() in {"x86_64", "amd64"}


# Optional tools that need a particular OS and CPU.
HOST_ONLY_TOOLS: dict[str, Callable[[], bool]] = {
    "run_clair3.sh": clair3_host_supported,
    "run_deepvariant": _x86_deepvariant_host,
    "wgse-deepvariant": _native_deepvariant_host,
    "GLIMPSE2_phase": imputation_host_supported,
    "GLIMPSE2_ligate": imputation_host_supported,
    "GLIMPSE2_chunk": imputation_host_supported,
    "GLIMPSE2_split_reference": imputation_host_supported,
}


def _built_for_host(tool: str) -> bool:
    return (
        sys.platform.startswith(PLATFORM_ONLY_TOOLS.get(tool, ("",)))
        and HOST_ONLY_TOOLS.get(tool, lambda: True)()
    )


def optional_dependency_tools() -> list[str]:
    """Return the optional dependency tools that apply to this platform."""
    tools = [tool for tool in OPTIONAL_TOOLS if _built_for_host(tool)]
    if sys.platform == "darwin":
        from wgsextract_cli.core._mac_aligner_paths import (
            MAC_PACKAGES,
            arm64_process,
            build_path,
        )

        machine = platform.machine()
        if arm64_process(machine):
            tools.extend(
                tool
                for tool in MAC_PACKAGES
                if build_path(tool, prefix=sys.prefix, machine=machine)
            )
    return tools


def platform_unavailable_tools() -> list[str]:
    """The optional tools that aren't built for this platform."""
    return [tool for tool in OPTIONAL_TOOLS if not _built_for_host(tool)]


PIXI_TOOL_ENVS = {
    "tar": "default",
    "curl": "default",
    "fastp": "default",
    "fastqc": "default",
    "multiqc": "multiqc",
    "vep": "vep",
    "vep-rs": "vep-rs",
    "vep-cache-builder": "vep-rs",
    "fastvep": "fastvep",
    "haplogrep3": "default",
    "haplocheck": "default",
    "gatk": "gatk",
    "delly": "delly",
    "cnvpytor": "cnvpytor",
    "spectre": "spectre",
    "mosdepth": "spectre",
    "freebayes": "freebayes",
    "samtools": "default",
    "bcftools": "default",
    "bgzip": "default",
    "tabix": "default",
    "java": "default",
    "java17": "java17",
    "sambamba": "default",
    "samblaster": "default",
    "bwa": "default",
    "bwa-mem2": "default",
    "bwa-mem3": "bwa-mem3",
    "minimap2": "default",
    "pbmm2": "pacbio",
    "pbsv": "pacbio",
    "sniffles": "pacbio",
    "htsfile": "default",
    "cyrius": "cyrius",
    "paraphase": "paraphase",
    "smn_caller.py": "smn",
    "fastq-extractor": "t1k",
    "genotyper": "t1k",
    "analyzer": "t1k",
    "ExpansionHunter": "expansionhunter",
    "LongTR": "longtr",
    "strkit": "strkit",
    "run_clair3.sh": "clair3",
    "wgse-clair3": "clair3-mps",
    "wgse-deepvariant": "deepvariant",
    "modkit": "modkit",
    "verifybamid2": "verifybamid2",
    "somalier": "somalier",
    "plink2": "plink2",
    "whatshap": "phasing",
    "longphase": "phasing",
    "GLIMPSE2_phase": "imputation",
    "GLIMPSE2_ligate": "imputation",
    "GLIMPSE2_chunk": "imputation",
    "GLIMPSE2_split_reference": "imputation",
    "granite": "granite",
    # Only through their own environments (never a `python` on PATH): pixi_env_tool.
    "pharmcat_python": "pharmcat",
    "cyrius_python": "cyrius",
}
# Environments without a Python of their own: their tools are probed from here.
PIXI_ENVS_WITHOUT_PYTHON = frozenset({"deepvariant", "delly", "java17", "plink2"})


# Interpreters only their own Pixi environment provides (its packages matter).
ENV_ONLY_TOOLS = frozenset({"pharmcat_python", "cyrius_python", "java17"})

TOOL_EXECUTABLE_ALIASES = {
    "pharmcat_python": ("python",),
    "cyrius_python": ("python",),
    "java17": ("java",),
}


# How to run a jar. Java writes in the ANSI code page on Windows (Haplogrep's
# banner has an "ö"); the CLI's output is UTF-8.
JAVA_JAR = ("java", "-Dstdout.encoding=UTF-8", "-Dstderr.encoding=UTF-8", "-jar")

WINDOWS_PIXI_SCRIPT_LAUNCHERS = {
    # FastQC 0.13's launcher is a Python script (0.12's was Perl).
    "fastqc": ("python",),
    "gatk": ("python",),
}

# Conda package that provides a tool in its Pixi environment, when the names differ.
PIXI_TOOL_PACKAGES = {
    "gatk": "gatk4",
    "java17": "openjdk",
    "vep": "ensembl-vep",
    "vep-cache-builder": "vep-rs",
    "pharmcat_python": "pandas",
    "cyrius_python": "cyrius",
    "smn_caller.py": "smncopynumbercaller",
    "fastq-extractor": "t1k",
    "genotyper": "t1k",
    "analyzer": "t1k",
    "ExpansionHunter": "expansionhunter",
    "LongTR": "longtr",
    "run_clair3.sh": "clair3",
    "modkit": "ont-modkit",
    "GLIMPSE2_phase": "glimpse-bio",
    "GLIMPSE2_ligate": "glimpse-bio",
    "GLIMPSE2_chunk": "glimpse-bio",
    "GLIMPSE2_split_reference": "glimpse-bio",
    "granite": "granite_suite",
    "spectre": "spectre_cnv",
}


def _tool_executable_names(tool: str) -> tuple[str, ...]:
    return TOOL_EXECUTABLE_ALIASES.get(tool, (tool,))
