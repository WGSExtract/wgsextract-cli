"""Inputs shared by the server's exhaustive path authorization tests."""

import ntpath
import typing
from typing import Any

from wgsextract_cli.server.operation_specs import (
    find_spec as find,
)
from wgsextract_cli.server.operation_specs import (
    spec_operations as operations,
)

_DATA = r"C:\data"
_FILE = _DATA + r"\in.vcf.gz"
_PANEL_CNV_PATHS = {
    "target_cnv": _DATA + r"\sample.target-cnv.tsv",
    "target_cnv_manifest": _DATA + r"\sample.target-cnv.tsv.manifest.json",
}
# Requests each operation accepts with every path inside _DATA, beyond its
# required fields; a field's companions are what it needs beside it.
_BASE_REQUESTS: dict[str, dict[str, Any]] = {
    "reads/align": {"r1": "C:/data/r1.fq"},
    "reads/realign": {"input": "C:/data/a.bam"},
    "qc/fastp": {"r1": _FILE},
    "workflow/batch": {"output": _DATA + r"\batch.csv"},
    # The library defaults to one outside the allowed folders.
    "library/examples/list": {"mygenomes_library": _DATA},
    "library/examples/get": {"mygenomes_library": _DATA, "starter": True},
    "library/examples/remove": {"mygenomes_library": _DATA, "test_genome": True},
    "reads/convert": {"to": "cram", "input": _FILE},
    # Each needs one thing to do.
    "reads/merge": {"inputs": [_DATA + r"\a.bam", _DATA + r"\b.bam"]},
    "reads/split": {"input": _FILE, "split_pairs": True},
    "reads/extract": {"region": "chrM"},
    "reads/subset": {"fraction": 0.5},
    "reads/region": {"formats": "bam"},
    "microarray/identify": {"input": _FILE},
    "qc/coverage": {"input": _FILE},
    "lookup/variant": {"locus": "GRCh38:chr1:1"},
    "consensus/phase": {"mother": _FILE},
    "microarray/merge": {"inputs": [_FILE, _DATA + r"\in2.vcf.gz"]},
    "microarray/liftover": {"input": _DATA + r"\genome.txt", "target": "38"},
    "vcf/site-evidence": {"alignment": _DATA + r"\sample.bam"},
    "vcf/compare": {"callset": [f"a={_FILE}", f"b={_FILE}"]},
    "call/impute": {"input": _FILE, "ref": _DATA},
    "annotate/regulatory": {"ref": _DATA},
    "annotate/gtex": {"ref": _DATA},
    "health/panel/audit": {"research_panel": True},
    "health/panel/bed": {"genes": ["BRCA1"]},
    "qc/vcf": {"input": _FILE},
    # The My Genomes library defaults to one in the home folder; add and set
    # each need one thing to do.
    **{
        f"library/{name}": {"mygenomes_library": _DATA}
        for name in ("list", "show", "scan", "remove", "import")
    },
    "library/add": {"mygenomes_library": _DATA, "paths": [_FILE]},
    "library/set": {
        "mygenomes_library": _DATA,
        "name": "Joe Bloggs",
        "r1": _DATA + r"\reads_R1.fq",
        "r2": _DATA + r"\reads_R2.fq",
    },
    "ref/get": {"genome": "hs38"},
    "ref/remove": {"genome": "hs38", "ref": _DATA},
    "ref/list": {"ref": _DATA},
    "ref/check": {"ref": _FILE, "count_ns": True},
    "data/get": {"dataset": "bootstrap", "ref": _DATA},
    "data/check": {"dataset": "bootstrap", "ref": _DATA},
    "data/remove": {"dataset": "clinvar", "ref": _DATA},
    "data/status": {"ref": _DATA},
    "data/list": {"ref": _DATA},
    "report/make": {"input": _FILE},
    "library/facts/show": {"input": _FILE},
    "library/facts/set": {"input": _FILE, "sex": "female"},
    "library/facts/unset": {"input": _FILE, "sex": True},
    "library/facts/detect-sex": {"input": _FILE},
}
_COMPANIONS: dict[tuple[str, str], dict[str, Any]] = {
    ("reads/basecall", "regions_bed"): {"alignment": _FILE, "regions_bed": _FILE},
    ("reads/basecall", "alignment"): {"alignment": _FILE, "regions_bed": _FILE},
    ("reads/convert", "r1"): {"to": "ubam", "input": None, "r1": _FILE},
    ("reads/convert", "r2"): {"to": "ubam", "input": None, "r1": _FILE},
    ("reads/merge", "input"): {
        "inputs": [],
        "input": _DATA + r"\s_L001_R1.fastq.gz",
        "merge_lanes": True,
    },
    ("methylation/regions", "phase_blocks"): {
        "input": _DATA + r"\haplotagged.bam",
        "partition_hp": True,
        "phase_blocks": _DATA + r"\phased.blocks.tsv",
    },
    ("call/impute", "vcf_input"): {"input": None, "vcf_input": _FILE},
    ("call/impute", "raw_input"): {"input": None, "raw_input": _FILE},
    ("vcf/site-evidence", "gvcf"): {"alignment": None, "gvcf": _FILE},
    ("health/panel/audit", "alignment_reference"): {
        "alignment": _DATA + r"\sample.bam"
    },
    ("health/panel/audit", "target_cnv"): _PANEL_CNV_PATHS,
    ("health/panel/audit", "target_cnv_manifest"): _PANEL_CNV_PATHS,
    ("data/get", "bed"): {"dataset": "regulatory", "ref": _DATA},
    ("data/get", "snapshot"): {"dataset": "ybrowse", "ref": _DATA},
    ("data/get", "chain"): {"dataset": "ybrowse", "grch37": True, "ref": _DATA},
    ("data/get", "spliceai_file"): {"dataset": "acmg-data", "ref": _DATA},
    ("data/get", "vep_cache"): {"dataset": "vep", "vep_cache": _DATA, "ref": _DATA},
    ("data/check", "spliceai_file"): {"dataset": "acmg-data", "ref": _DATA},
    ("data/check", "vep_cache"): {"dataset": "vep", "vep_cache": _DATA, "ref": _DATA},
    ("data/remove", "vep_cache"): {"dataset": "vep", "vep_cache": _DATA, "ref": _DATA},
    ("data/recheck", "save_answers"): {"online": True},
}


def _path_value(item: Any, path: str) -> Any:
    return [path] if typing.get_origin(item.base_type) in (tuple, list) else path


def _filler(item: Any) -> Any:
    if item.spec.path:
        return _path_value(item, _DATA if item.spec.path == "directory" else _FILE)
    if item.spec.choices:
        return item.spec.choices[0]
    return {int: 1, float: 1.0, bool: True}.get(item.base_type, "x")


def _base_request(name: str) -> dict[str, Any]:
    op = find(name)
    body = {f.name: _filler(f) for f in op.fields() if f.required}
    if any(f.name == "outdir" for f in op.fields()):
        body["outdir"] = _DATA
    return {**body, **_BASE_REQUESTS.get(name, {})}


_EVERY_PATH = [
    (name, item.name)
    for name, op in operations().items()
    for item in op.fields()
    if item.spec.path and not item.spec.local_only
]


class _RecordingFlavour:
    """Windows path rules on any OS, recording what would touch the disk."""

    def __init__(self) -> None:
        self.opened: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(ntpath, name)

    def abspath(self, path: str) -> str:
        assert ntpath.isabs(path), path  # else it would read the working folder
        return ntpath.normpath(path)

    def realpath(self, path: str) -> str:
        self.opened.append(path)
        return ntpath.normpath(path)


_IN = r"C:\data\a.bam"


_ALIGN_REQUESTS = {
    # Windows accepts slash separators. On POSIX, the native API otherwise
    # sees the backslashes as part of the read-group file name.
    "reads/align": {"r1": "C:/data/r1.fq", "ref": r"C:\data\ref.fa"},
    "reads/realign": {"input": "C:/data/a.bam", "ref": r"C:\data\ref.fa"},
}


_VCF_FILE_OPS = (
    "annotate/custom", "vcf/filter", "vcf/export", "consensus/apply", "vcf/trio",
    "annotate/clinvar", "annotate/revel", "annotate/phylop", "annotate/cadd", "annotate/gerp",
    "annotate/gnomad", "annotate/spliceai", "annotate/alphamissense", "annotate/pharmgkb",
    "health/pgx", "annotate/regulatory", "annotate/gtex", "annotate/chain",
)  # fmt: skip
_VCF_PATHS = [
    (op, item)
    for op in _VCF_FILE_OPS
    for item in find(op).fields()
    if item.spec.path and not item.spec.local_only
]


_REF_PATHS = [
    (name, item)
    for name, op in operations().items()
    if name.startswith("ref/")
    for item in op.fields()
    if item.spec.path and not item.spec.local_only
]


_PET_ANALYZE_REQUESTS = {
    "workflow/run": {"input": _IN},
    "workflow/batch": {
        "directory": r"C:\data",
        "output": r"C:\data\batch.csv",
    },
}
_PET_ANALYZE_PATHS = [
    (op, item)
    for op in _PET_ANALYZE_REQUESTS
    for item in find(op).fields()
    if item.spec.path and not item.spec.local_only
]


_CALLER_OPS = ("call/cnv", "call/sv", "call/small", "call/phase")
_CALLER_PATHS = [
    (op, item)
    for op in _CALLER_OPS
    for item in find(op).fields()
    if item.spec.path or item.spec.may_name_file
]


_REPAIR_PATHS = [
    (op, item)
    for op in ("reads/repair", "vcf/repair")
    for item in find(op).fields()
    if item.spec.path or item.spec.may_name_file
]


_SIGN_PATHS = [
    (op, item)
    for op in ("sign/create", "sign/verify")
    for item in find(op).fields()
    if item.spec.path or item.spec.may_name_file
]
_SIGN_REQUESTS = {
    "sign/create": {"paths": [r"C:\data\a.bam"], "outdir": r"C:\data"},
    "sign/verify": {"manifest": r"C:\data\SHA256SUMS"},
}


_EXAMPLE_PATHS = [
    (op, item)
    for op in (
        "library/examples/list",
        "library/examples/get",
        "library/examples/remove",
    )
    for item in find(op).fields()
    if item.spec.path or item.spec.may_name_file
]


_TYPING_PATHS = [
    (op, item)
    for op in (
        "health/cyp2d6",
        "health/hla",
        "health/smn",
        "health/repeats",
        "health/target-cnv",
    )
    for item in find(op).fields()
    if item.spec.path or item.spec.may_name_file
]


_VEP_PATHS = [
    item
    for item in find("annotate/vep").fields()
    if item.spec.path or item.spec.may_name_file
]


_METHYLATION_PATHS = [
    item
    for item in find("methylation/pileup").fields()
    if item.spec.path or item.spec.may_name_file
]


# Each backend's region list: DeepVariant splits on whitespace, Parabricks
# (deepvariant/gatk --gpu) and GATK on commas.
_REGION_LISTS = [
    (
        "call/small",
        {
            "caller": "deepvariant",
        },
        " ",
    ),
    ("call/small", {"caller": "deepvariant", "gpu": True}, ","),
    (
        "call/small",
        {
            "caller": "gatk",
        },
        ",",
    ),
]
