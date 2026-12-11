"""Offline repair targets; only existing operations are offered."""

import os
import stat
from pathlib import Path

from wgsextract_cli.core.alignment.bwa_index import INDEX_SUFFIXES
from wgsextract_cli.core.alignment.splice import BGZF_EOF, CRAM3_EOF
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.bwa_mem2 import INDEX_SUFFIXES as MEM2_INDEX_SUFFIXES
from wgsextract_cli.core.errors import ArtifactProblem, WGSExtractError
from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.ref_library.assets import is_fasta_path, reference_dict_path
from wgsextract_cli.core.variant_integrity import variant_end_stamp

from .index_access import index_access_problem
from .request_paths import PathGuard
from .transport import ReadinessRepair, RepairHint


def repair_hint(op: ReadinessRepair, path: Path, **params: str | bool) -> RepairHint:
    return {"op": op, "path": str(path), "params": params}


def index_hint(
    path: Path, kind: str, guard: PathGuard, sidecar: str | None = None
) -> RepairHint | None:
    if kind not in {"bam", "cram", "vcf", "bcf"} or not guard.allows(path):
        return None
    try:
        if kind in {"bam", "cram"} and not alignment_indexable(path, kind):
            return None
        if kind in {"vcf", "bcf"} and (
            not is_bgzf(str(path)) or variant_end_stamp(path, known_bgzf=True)
        ):
            return None
    except WGSExtractError:
        return None
    # A short sidecar name can belong to a second alignment or variant file.
    if (sidecar and not sidecar.startswith(f"{path}.")) or index_access_problem(
        path, kind, guard
    ):
        return None
    op: ReadinessRepair = "reads/index" if kind in {"bam", "cram"} else "vcf/index"
    return repair_hint(op, path, input=str(path))


def alignment_indexable(path: Path, kind: str) -> bool:
    """Read only the format version and trailer; Library does not run samtools."""
    try:
        with path.open("rb") as stream:
            marker = BGZF_EOF
            if kind == "cram":
                header = stream.read(5)
                if not header.startswith(b"CRAM"):
                    return False
                if header != b"CRAM\x03":
                    return True  # Older CRAM uses another trailer.
                marker = CRAM3_EOF
            stream.seek(-len(marker), os.SEEK_END)
            return stream.read(len(marker)) == marker
    except OSError:
        return False


def sort_hint(path: Path) -> RepairHint:
    return repair_hint("reads/sort", path, input=str(path))


def bgzf_hint(path: Path, *, quick: bool = False) -> RepairHint:
    return repair_hint("vcf/compress", path, input=str(path), new_copy=quick)


def vcf_sort_hint(path: Path, *, quick: bool = False) -> RepairHint:
    return repair_hint("vcf/sort", path, input=str(path), new_copy=quick)


def reference_download_hint(path: Path, code: str) -> RepairHint:
    return {**repair_hint("ref/library", path, install=code), "requires_consent": True}


def fasta_sidecars(path: Path) -> tuple[Path, ...]:
    if not is_fasta_path(path):
        return ()
    try:
        compressed = path.name.lower().endswith((".gz", ".bgz", ".bgzf"))
        if compressed and (is_cloud_offline_path(path) or not is_bgzf(str(path))):
            return ()  # Plain gzip can't be indexed in place; never sniff online-only files.
    except WGSExtractError:
        return ()
    sidecars = (Path(f"{path}.fai"), Path(reference_dict_path(path)))
    return (*sidecars, Path(f"{path}.gzi")) if compressed else sidecars


def safe_ref_index_destination(path: Path, guard: PathGuard, aligner: str) -> bool:
    if (
        not guard.allows(path)
        or not guard.allows(path.parent)
        or not os.access(path.parent, os.W_OK)
    ):
        return False
    indexes = MEM2_INDEX_SUFFIXES if aligner == "bwa-mem2" else INDEX_SUFFIXES
    suffixes = (
        *indexes,
        f".{aligner}.pending",
        f".{aligner}.complete",
        ".bwa-index.lock",
    )
    for sidecar in (
        *fasta_sidecars(path),
        *(Path(f"{path}{suffix}") for suffix in suffixes),
    ):
        if not guard.allows(sidecar):
            return False
        try:
            info = sidecar.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
    return True


def fasta_index_hint(path: Path, guard: PathGuard) -> RepairHint | None:
    if not fasta_sidecars(path) or not safe_ref_index_destination(path, guard, "bwa"):
        return None
    return repair_hint("ref/index", path, ref=str(path), download=False)


def failed_job_hint(
    code: str | None, problem: ArtifactProblem, guard: PathGuard
) -> RepairHint | None:
    path = Path(problem.path).expanduser().absolute()
    if not guard.allows(path):
        return None
    if code in {"index_missing", "index_stale", "index_mismatch"}:
        return index_hint(path, problem.kind, guard, problem.sidecar)
    if code in {"reference_missing", "reference_mismatch", "assembly_mismatch"}:
        return repair_hint("ref/library-list", path)
    return None
