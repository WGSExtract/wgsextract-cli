"""Bounded preflight diagnostics for diploid consensus FASTA (``.dfna``) inputs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from wgsextract_cli.api._params import Params
from wgsextract_cli.core import read_scope
from wgsextract_cli.core.artifact_facts import index_paths
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.raw._io import peek_dfna_header
from wgsextract_cli.core.raw.reader import infer_dfasta_build, is_hfasta_path
from wgsextract_cli.core.ref_library.bounded import read_bounded_fai
from wgsextract_cli.core.utils import WGSExtractError

from .path_guard import PathGuard
from .preflight_analysis_data import Asset, check_analysis_data
from .transport import Diagnostic

_DFASTA_REFERENCE = frozenset({"consensus/to-gvcf", "lineage/y-private"})


def check_dfasta(
    name: str,
    field: str,
    path: Path,
    params: Params,
    values: Mapping[str, Any],
    guard: PathGuard,
    prerequisites: set[Asset],
    readiness: Any,
    *,
    make_diagnostic: Callable[..., Diagnostic],
    reference_check: Callable[..., list[Diagnostic]],
) -> tuple[list[Diagnostic], str | None, dict[str, int]]:
    """Inspect a ``.dfna`` / ``.hfna`` input cheaply without scanning sequences."""
    is_hfasta = is_hfasta_path(path)
    kind_label = "hFASTA" if is_hfasta else "dFASTA"
    kind_word = "haploid" if is_hfasta else "diploid"
    header_obj = peek_dfna_header(path)
    if header_obj is None:
        return (
            [
                make_diagnostic(
                    "dfasta_header_unreadable",
                    field,
                    f"The {kind_word} FASTA header could not be read.",
                    path=path,
                    severity="error",
                )
            ],
            None,
            {},
        )
    rows: list[Diagnostic] = []
    meta = header_obj.modifiers
    compressed = path.name.casefold().endswith((".gz", ".bgz"))
    try:
        indexable = is_bgzf(str(path)) if compressed else True
    except WGSExtractError:
        indexable = False
    if compressed and not indexable:
        rows.append(
            make_diagnostic(
                "dfasta_not_bgzf",
                field,
                f"Plain gzipped {kind_label} cannot be indexed for random access; recompress with bgzip for faster queries.",
                path=path,
            )
        )
    lengths: dict[str, int] = {}
    found_indexes = (
        index_paths(path, "hfasta" if is_hfasta else "dfasta") if indexable else ()
    )
    if indexable:
        try:
            src_mtime = path.stat().st_mtime_ns
        except OSError:
            src_mtime = 0
        fai_path = Path(found_indexes[0]) if found_indexes else None
        gzi_path = Path(f"{path}.gzi") if compressed else None
        gzi_ok = (
            True
            if gzi_path is None
            else (read_scope.may_follow(gzi_path) and gzi_path.is_file())
        )
        if fai_path is None or not gzi_ok:
            rows.append(
                make_diagnostic(
                    "index_missing",
                    field,
                    f"No usable .fai/.gzi index was found alongside the {kind_label}; sequential reading will be used.",
                    path=path,
                )
            )
        else:
            try:
                mtimes = [fai_path.stat().st_mtime_ns]
                if gzi_path is not None:
                    mtimes.append(gzi_path.stat().st_mtime_ns)
                if min(mtimes) < src_mtime:
                    rows.append(
                        make_diagnostic(
                            "index_stale",
                            field,
                            f"The {kind_label} index is older than the input file.",
                            path=path,
                        )
                    )
            except OSError:
                pass
            _, lengths = read_bounded_fai(
                path,
                allowed=lambda p: guard.allows(p) and not is_cloud_offline_path(p),
            )
    if not lengths and (raw_ln := meta.get("LN")):
        try:
            lengths = {header_obj.name: int(raw_ln)}
        except ValueError:
            lengths = {}
    build = infer_dfasta_build(meta, lengths or None)
    if name in _DFASTA_REFERENCE or (
        name == "inspect" and bool(values.get("verify_md5"))
    ):
        reference_rows = reference_check(
            name,
            field,
            path,
            "dfasta",
            "",
            lengths,
            build,
            params,
            guard,
            readiness,
            required=True,
        )
        rows.extend(reference_rows)
        if any(row["code"] == "reference_unconfirmed" for row in reference_rows):
            prerequisites.add(Asset("Reference FASTA"))
    rows.extend(check_analysis_data(name, field, params, values, prerequisites, build))
    return rows, build, lengths
