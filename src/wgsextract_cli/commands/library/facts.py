"""`library facts [show|set|unset|detect-sex]`: a sample's workspace, wgsextract.sample.toml."""

import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from wgsextract_cli.api._specs.library import (
    LibraryFactsDetectSexParams,
    LibraryFactsSetParams,
    LibraryFactsShowParams,
    LibraryFactsUnsetParams,
)
from wgsextract_cli.core import online_only, read_scope
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.artifact_facts import index_paths
from wgsextract_cli.core.builds import display_build
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.paths import is_cloud_offline_path, stat_identity_time_ns
from wgsextract_cli.core.quick_sex import (
    MULTISAMPLE_REASON,
    SexEvidence,
    verified_single_sample_variant,
)
from wgsextract_cli.core.quick_sex import (
    detect_sex as screen_file_sex,
)
from wgsextract_cli.core.raw.reader import is_cfasta_path
from wgsextract_cli.core.results import current_result, fingerprint, human_output
from wgsextract_cli.core.sample_context import current_workspace
from wgsextract_cli.core.sample_types import OverrideChanges
from wgsextract_cli.core.sample_workspace import (
    FACTS,
    WORKSPACE_FILE,
    SampleWorkspace,
    workspace_for,
)
from wgsextract_cli.core.variant_files import is_vcf_path, verify_paths_exist
from wgsextract_cli.core.y_lineage_gate import resolve_y_lineage_reference

_RAW_CANDIDATE_SUFFIXES = (
    ".raw",
    ".raw.gz",
    ".txt",
    ".txt.gz",
    ".csv",
    ".csv.gz",
    ".tsv",
    ".tsv.gz",
    ".zip",
)

_LABEL_WIDTH = 15


def _value(value: object) -> str:
    if isinstance(value, dict):
        return ", ".join(f"{k} {v}" for k, v in value.items())
    return str(value)


def _report(
    params: LibraryFactsShowParams | LibraryFactsSetParams | LibraryFactsUnsetParams,
) -> None:
    workspace = SampleWorkspace(params.folder)
    data = workspace.describe(params.input)
    current_result().set_details(data)
    human_output(f"Sample workspace: {data['path']}")
    if data["problem"]:
        human_output(f"  Ignored: {data['problem']}")
    elif not data["exists"]:
        human_output("  Nothing recorded yet.")
    overrides = data["overrides"]
    if overrides:
        human_output(
            "Overrides for every file: "
            + ", ".join(f"{k} = {v}" for k, v in overrides.items())
        )
    elif not any("overrides" in entry for entry in data["files"].values()):
        human_output(
            "Overrides: none (set with 'wgsextract library facts set --sex Female')"
        )
    if "effective" in data:
        human_output(f"\nIn effect for {data['file']}:")
        effective = data["effective"]
        for name in FACTS:
            fact = effective.get(name)
            if fact is None:
                continue
            source = (
                "your override"
                if fact["source"] == "override"
                else ", ".join(
                    x for x in (fact.get("method"), fact.get("confidence")) if x
                )
                + (f"; {fact['at'][:10]}" if fact.get("at") else "")
            )
            shown = (
                display_build(str(fact["value"])) or str(fact["value"])
                if name == "build"
                else _value(fact["value"])
            )
            human_output(
                f"  {FACTS[name].name.replace('_', ' ').capitalize():<{_LABEL_WIDTH}}"
                f"{shown}  ({source})"
            )
        if not effective:
            human_output("  nothing recorded; run 'wgsextract inspect' to detect it.")
    if data["files"]:
        human_output("\nRecorded files:")
        for key, entry in data["files"].items():
            note = {
                "current": "",
                "changed": " (file changed since; re-detected on next use)",
                "missing": " (file not found)",
            }[entry["status"]]
            line = ", ".join(entry["facts"]) or "no detected facts"
            own = entry.get("overrides")
            if own:
                values = ", ".join(f"{k} = {v}" for k, v in own["values"].items())
                stale = (
                    " (file changed since; ignored)"
                    if own["status"] != "current"
                    else ""
                )
                line += f"; overrides: {values}{stale}"
            human_output(f"  {key}: {line}{note}")
    if data["outputs"]:
        human_output("\nResults:")
        for key, output in data["outputs"].items():
            human_output(
                f"  {key}: {output.get('command', '?')}, {output.get('status', '?')}"
                f", {str(output.get('at', ''))[:10]}"
            )


def run_show(params: LibraryFactsShowParams) -> None:
    _report(params)


def run_set(params: LibraryFactsSetParams) -> None:
    changes: OverrideChanges = {}
    if params.sex is not None:
        changes["sex"] = params.sex
    if params.platform is not None:
        changes["platform"] = params.platform
    SampleWorkspace(params.folder).set_overrides(changes, params.input)
    _report(params)


def run_unset(params: LibraryFactsUnsetParams) -> None:
    changes: OverrideChanges = {}
    if params.sex:
        changes["sex"] = None
    if params.platform:
        changes["platform"] = None
    SampleWorkspace(params.folder).set_overrides(changes, params.input)
    _report(params)


def _is_microarray_raw_candidate(path: Path) -> bool:
    suffix = path.suffix.lower()
    if suffix in {".bam", ".cram", ".bcf"} or is_vcf_path(path) or is_cfasta_path(path):
        return False
    return path.name.lower().endswith(_RAW_CANDIDATE_SUFFIXES)


def _has_online_only_fasta_index(fasta: Path) -> bool:
    for suffix in (".fai", ".gzi"):
        sidecar = Path(f"{fasta}{suffix}")
        if read_scope.may_follow(sidecar) and is_cloud_offline_path(sidecar):
            return True
    return False


def _has_online_only_sidecar_index(path: Path, *, is_raw: bool) -> bool:
    if is_raw:
        return False
    if is_cfasta_path(path):
        return _has_online_only_fasta_index(path)
    suffix = path.suffix.lower()
    if suffix in {".bam", ".cram"}:
        kind = suffix[1:]
    elif is_vcf_path(path):
        kind = "bcf" if suffix == ".bcf" else "vcf"
    else:
        return False
    return any(is_cloud_offline_path(Path(idx)) for idx in index_paths(path, kind))


def _portable_input_signature(path: Path) -> dict[str, int | str] | None:
    """File identity matching Go daemon's FileStamp.PythonTuple() across Unix
    (ctime_ns) and Windows (CreationTime via stat_identity_time_ns)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    digest = fingerprint(str(path))
    if digest is None:
        return None
    return {
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": stat_identity_time_ns(st),
        "device": st.st_dev,
        "inode": st.st_ino,
        "fingerprint": digest,
    }


def _cram_header_has_online_only_ref(input_path: Path) -> bool:
    """Fail closed if the CRAM header cannot be read or any local @SQ UR:
    reference (regardless of tag order) or its .fai/.gzi is online-only."""
    with online_only.local_reads_only():
        try:
            header = read_cram_header(input_path)
        except (OnlineOnlyError, OSError):
            return True
    if header is None:
        return True
    for line in header.splitlines():
        if not line.startswith("@SQ\t"):
            continue
        for token in line.split("\t")[1:]:
            if not token.startswith("UR:"):
                continue
            uri = token[3:]
            if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", uri) and not uri.startswith(
                "file://"
            ):
                continue
            local = Path(unquote(uri.removeprefix("file://")))
            if not read_scope.may_follow(local):
                continue
            if is_cloud_offline_path(local) or _has_online_only_fasta_index(local):
                return True
    return False


def _resolve_local_cram_ref(
    input_path: Path, ref: Path | None
) -> tuple[Path | None, bool]:
    """Return ``(local_ref, blocked_online_only)``.

    Distinguishes an explicitly or header-referenced online-only FASTA / sidecar
    from no reference supplied so callers fail closed instead of dropping ``ref``.
    """
    if input_path.suffix.lower() != ".cram":
        return None, False
    if ref is not None:
        ref = ref.expanduser().absolute()
        if not read_scope.may_follow(ref):
            return None, False
        if is_cloud_offline_path(ref) or _has_online_only_fasta_index(ref):
            return None, True
        if ref.is_file():
            return ref, False
        if not ref.is_dir():
            return None, False
    with online_only.local_reads_only():
        try:
            resolved = resolve_y_lineage_reference(input_path, ref).fasta
        except OnlineOnlyError:
            return None, True
        except (OSError, WGSExtractError):
            resolved = None
    if resolved:
        candidate = Path(resolved)
        if not read_scope.may_follow(candidate):
            return None, False
        if is_cloud_offline_path(candidate) or _has_online_only_fasta_index(candidate):
            return None, True
        return candidate, False
    if _cram_header_has_online_only_ref(input_path):
        return None, True
    return None, False


def _resolve_workspace_for_input(input_path: Path) -> SampleWorkspace | None:
    """Resolve the sample workspace owning ``input_path`` in strict precedence:
    1. explicit active workspace (e.g. --genome),
    2. registered My Genomes owning entry,
    3. adjacent workspace in ``input_path``'s folder.
    """
    active = current_workspace()
    if (
        active is not None
        and read_scope.may_follow(active.folder)
        and read_scope.may_follow(active.path)
    ):
        return active
    from wgsextract_cli.core.mygenomes.catalog import library_root
    from wgsextract_cli.core.mygenomes.outputs import owning_entry

    root = library_root()
    if read_scope.may_follow(root):
        try:
            entry = owning_entry(input_path, root=root)
        except Exception:  # noqa: BLE001 - best-effort owning-genome lookup
            entry = None
        if (
            entry is not None
            and read_scope.may_follow(entry.folder)
            and read_scope.may_follow(entry.folder / WORKSPACE_FILE)
        ):
            return SampleWorkspace(entry.folder)
    return workspace_for(input_path)


def run_detect_sex(params: LibraryFactsDetectSexParams) -> None:
    result = current_result()
    input_path = params.input.expanduser().absolute()
    verify_paths_exist({"--input": str(input_path)})

    is_raw = params.raw or _is_microarray_raw_candidate(input_path)
    signature: dict[str, int | str] | None = None
    if is_cloud_offline_path(input_path) or _has_online_only_sidecar_index(
        input_path, is_raw=is_raw
    ):
        effective = SexEvidence(method="the file is online-only; sex was not checked")
        observed: SexEvidence | None = effective
    else:
        ref, ref_online_only = _resolve_local_cram_ref(input_path, params.ref)
        if ref_online_only:
            effective = SexEvidence(
                method="the file is online-only; sex was not checked"
            )
            observed = effective
        else:
            before_sig = _portable_input_signature(input_path)
            workspace = _resolve_workspace_for_input(input_path)
            with online_only.local_reads_only():
                # Always measure fresh bytes via detect_sex (never reusing
                # fingerprint-only workspace.detected or cached_sex_call) so
                # input_signature binds directly to what was screened.
                if is_vcf_path(input_path) and not verified_single_sample_variant(
                    input_path
                ):
                    observed = SexEvidence(method=MULTISAMPLE_REASON)
                else:
                    observed = screen_file_sex(input_path, ref=ref, raw=is_raw)
            after_sig = _portable_input_signature(input_path)
            if before_sig is None or after_sig != before_sig:
                effective = SexEvidence(method="the input changed while screening sex")
                observed = effective
            else:
                signature = before_sig
                effective = observed
                if (
                    workspace is not None
                    and read_scope.may_follow(workspace.path)
                    and read_scope.may_follow(input_path)
                ):
                    overrides = (
                        workspace.file_overrides(input_path)
                        if observed.method == MULTISAMPLE_REASON
                        else workspace.overrides(input_path)
                    )
                    if (declared := overrides.get("sex")) is not None:
                        effective = SexEvidence(declared, "declared", "high", True)

    fingerprint = str(signature["fingerprint"]) if signature is not None else None
    observed_ev = observed if observed is not None else effective
    result.add_metrics(
        sex=effective.value,
        sex_method=effective.method,
        sex_confidence=effective.confidence,
        declared=effective.declared,
    )
    if effective.declared and observed is not None:
        result.add_metrics(
            observed_sex=observed.value,
            observed_sex_method=observed.method,
            observed_sex_confidence=observed.confidence,
        )

    details: dict[str, Any] = {
        "file": str(input_path),
        "input_fingerprint": fingerprint,
        "input_signature": signature,
        "sex": effective.value,
        "sex_method": effective.method,
        "sex_confidence": effective.confidence,
        "declared": effective.declared,
        "supported": effective.supported,
        "sex_inference_version": FACTS["sex"].version,
        "observed": {
            "value": observed_ev.value,
            "method": observed_ev.method,
            "confidence": observed_ev.confidence,
            "declared": False,
            "supported": observed_ev.supported,
        },
    }
    result.set_details(details)

    source = (
        "declared"
        if effective.declared
        else f"{effective.method}; {effective.confidence} confidence"
    )
    human_output(f"Sample sex: {effective.value} ({source})")
    if effective.declared and observed is not None:
        human_output(
            f"Observed:   {observed.value} "
            f"({observed.method}; {observed.confidence} confidence)"
        )


__all__ = ["run_detect_sex", "run_set", "run_show", "run_unset"]
