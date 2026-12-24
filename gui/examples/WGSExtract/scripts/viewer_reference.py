"""Resolve the viewer's reference locally using the CLI's sequence dictionary."""

import argparse
import json
import os
import stat
from collections.abc import Iterable
from itertools import islice
from pathlib import Path
from typing import Any


def mitochondrial_origin(fasta: str, lengths: dict[str, int]) -> str:
    """ "rCRS" when the FASTA's mitochondrion is numbered as the rCRS, else what
    it is instead, or "" when it has none. Length can't tell: CHM13v2.0's chrM
    is as long as the rCRS but starts elsewhere round the circle."""
    from wgsextract_cli.core.ref_library.mitochondrial import fasta_mito, mito_origin

    name = next((n for n in lengths if n.upper() in {"CHRM", "CHRMT", "MT", "M"}), "")
    sequence = fasta_mito(fasta, name) if name else None
    return (mito_origin(sequence) or "unrecognised") if sequence else ""


# The most approvals one viewer request may carry (maxApprovedOnlineOnly in
# viewer-context.ts). A problem never names more files than this leaves room for.
MAX_APPROVED_ONLINE_ONLY = 64

# The most stdout openLibraryViewer (viewer-session.ts) reads from this script.
MAX_RESPONSE_BYTES = 65_536

# Bounds for --approved-online-only-file: at most MAX_APPROVED_ONLINE_ONLY
# paths plus one canonical track alias, each up to 4096 chars (viewer-context.ts).
MAX_APPROVAL_FILE_ENTRIES = MAX_APPROVED_ONLINE_ONLY + 1
MAX_APPROVAL_FILE_BYTES = 1_048_576


class OnlineOnlyApprovals:
    """The online-only files the person was shown and approved. The viewer
    reads no other online-only file: reading one downloads it."""

    def __init__(self, paths: Iterable[str] = ()) -> None:
        approved = set(paths)
        self.count = len(approved)
        self._keys = {_online_only_key(path) for path in approved}

    def allows(self, path: str | Path) -> bool:
        return _online_only_key(path) in self._keys

    def unapproved(self, paths: Iterable[Path]) -> list[Path]:
        from wgsextract_cli.core.paths import is_cloud_offline_path

        return [
            path
            for path in paths
            if is_cloud_offline_path(path) and not self.allows(path)
        ]


def _online_only_key(path: str | Path) -> str:
    # Both sides are paths this script derived, so no case-folding: on a
    # case-sensitive filesystem a case-different name is another file.
    return os.path.abspath(os.fspath(path))


def _online_only_problem(
    files: list[Path], approvals: OnlineOnlyApprovals
) -> dict[str, Any]:
    """Name every file to approve; the request that approves them proceeds,
    unless it would carry more approvals than one request may, or naming them
    would print more than the viewer reads."""
    if approvals.count + len(files) > MAX_APPROVED_ONLINE_ONLY:
        return {"problem": "onlineOnlyTooMany"}
    problem = {
        "problem": "trackOnlineOnly",
        "fileName": ", ".join(file.name for file in files),
        "onlineOnlyPaths": [os.path.abspath(file) for file in files],
    }
    if _printed_bytes(problem) > MAX_RESPONSE_BYTES:
        return {"problem": "onlineOnlyTooMany"}
    return problem


def _response_text(response: dict[str, Any]) -> str:
    return json.dumps(response)


def _printed_bytes(response: dict[str, Any]) -> int:
    """The bytes main prints for a response, with print's newline, which is
    two bytes on Windows."""
    return len(_response_text(response).encode("utf-8")) + len(os.linesep)


def _sampled_files(fasta: str) -> list[Path]:
    """The files VCF detection reads to sample a candidate FASTA, index first."""
    files = [Path(f"{fasta}.fai"), Path(fasta)]
    if fasta.lower().endswith((".gz", ".bgz", ".bgzf")):
        files.append(Path(f"{fasta}.gzi"))
    return files


def _fasta_files(fasta: str, *, dictionary: bool = False) -> list[Path]:
    """Every file the viewer reads for a FASTA it selects, index first."""
    from wgsextract_cli.core.ref_library.assets import reference_dict_path
    from wgsextract_cli.core.ref_library.download_manifest import manifest_path

    files = [*_sampled_files(fasta), manifest_path(Path(fasta))]
    if dictionary:
        files.append(Path(reference_dict_path(fasta)))
    return files


def _candidate_index(
    fasta: str, approvals: OnlineOnlyApprovals, *, dictionary: bool = False
) -> tuple[dict[str, int] | None, list[Path]]:
    """A candidate's contig lengths, or None when its index is online-only and
    unapproved, with the candidate's files that still need approval."""
    from wgsextract_cli.core.ref_library.assets import read_fai_lengths

    files = _fasta_files(fasta, dictionary=dictionary)
    blocked = approvals.unapproved(files)
    index = files[0]
    if index in blocked:
        return None, blocked
    return read_fai_lengths(fasta, allow_online_only=approvals.allows(index)), blocked


def _detection_blockers(root: str, approvals: OnlineOnlyApprovals) -> list[Path] | None:
    """The unapproved online-only files VCF body sampling could read in the
    genomes folder, or None when the folder can't be listed within bounds."""
    from wgsextract_cli.core.ref_library.assets import (
        ReferenceProbe,
        is_fasta_path,
        reference_genomes_dir,
    )

    folder = Path(reference_genomes_dir(root))
    if not folder.is_dir():
        return []
    limit = ReferenceProbe().max_entries
    try:
        with os.scandir(folder) as listing:
            names = [entry.name for entry in islice(listing, limit + 1)]
    except OSError:
        return None
    if len(names) > limit:
        return None
    return [
        file
        for name in sorted(names)
        if is_fasta_path(name)
        for file in approvals.unapproved(_sampled_files(str(folder / name)))
    ]


def _vcf_fallback_fasta(
    input_path: str,
    header: str,
    lengths: dict[str, int],
    candidates: list[str | None],
    directories: list[Path],
    root: str,
    approvals: OnlineOnlyApprovals,
) -> tuple[tuple[str, dict[str, int]] | None, list[Path]]:
    """Match an installed FASTA for a VCF using Basic Info's workspace build or
    layered VCF reference detection when exact ##contig equality doesn't match."""
    from wgsextract_cli.core import sample_workspace
    from wgsextract_cli.core.builds import (
        CHR1_LENGTH_BUILDS,
        build_from_path,
        canonical_build,
    )
    from wgsextract_cli.core.dependencies import get_tool_path
    from wgsextract_cli.core.utils import run_command
    from wgsextract_cli.core.vcf_reference import identify_vcf_reference

    recorded_build: str | None = None
    ws = sample_workspace.workspace_for(input_path)
    if ws is not None:
        fact = ws.detected("build", input_path)
        if fact and isinstance(fact.value, str):
            recorded_build = canonical_build(fact.value)

    # Detection asks the approvals about each online-only file just before it
    # reads it, so a file that turns online-only after this listing stays
    # unread. The listing only names the files to approve.
    blockers = _detection_blockers(root, approvals)
    detection = identify_vcf_reference(
        input_path,
        ref_lib_dir=root,
        header=header,
        allow_body_sampling=recorded_build is None,
        may_read_online_only=approvals.allows,
    )
    build = detection.build or recorded_build
    if not build:
        return None, blockers or []

    present_contigs: list[str] = []
    tabix = get_tool_path("tabix")
    if tabix and any(Path(input_path + ext).is_file() for ext in (".tbi", ".csi")):
        res = run_command([tabix, "-l", input_path], capture_output=True, check=False)
        if res.returncode == 0:
            present_contigs = [
                line.strip() for line in res.stdout.splitlines() if line.strip()
            ]
    naming = detection.naming
    if not naming and present_contigs:
        naming = (
            "Chr"
            if any(c.startswith(("chr", "CHR")) for c in present_contigs)
            else "Num"
        )

    pending: list[Path] = []
    for fasta in candidates:
        if not fasta or not any(
            Path(fasta).resolve().is_relative_to(directory.resolve())
            for directory in directories
        ):
            continue
        installed, blocked = _candidate_index(fasta, approvals)
        if installed is None:
            pending = pending or blocked
            continue
        if not installed:
            continue
        chr1 = next(
            (installed[n] for n in ("chr1", "1", "CHR1") if n in installed), None
        )
        fasta_build = (
            CHR1_LENGTH_BUILDS.get(chr1)
            if chr1 is not None
            else build_from_path(Path(fasta).name)
        )
        if fasta_build != build:
            continue
        if present_contigs:
            if not all(
                name in installed
                and (name not in lengths or installed[name] == lengths[name])
                for name in present_contigs
            ):
                continue
        elif naming == "Chr" and not any(k.startswith("chr") for k in installed):
            continue
        elif naming == "Num" and "1" not in installed:
            continue
        if blocked:
            pending = pending or blocked
            continue
        return (fasta, installed), []
    return None, pending


def _is_cfasta_path(path: str) -> bool:
    lower = path.lower()
    return lower.endswith((".cfa", ".cfa.gz", ".bfa", ".bfa.gz"))


def _cfasta_lengths_and_locus(input_path: str) -> tuple[dict[str, int], str]:
    from wgsextract_cli.core.raw.reader import ConsensusFastaReader

    with ConsensusFastaReader(input_path) as reader:
        lengths = dict(reader.known_contig_lengths)
        if not lengths:
            return {}, ""
        preferred = next(
            (name for name in ("chr1", "1", "CHR1") if name in lengths),
            next(iter(lengths)),
        )
        chrom_len = lengths[preferred]
        window = min(120, chrom_len)
        # Probe a few positions past the telomere for a called (non-N) base.
        probes = (
            [1_000_000, 10_000_000, 50_000_000, 100_000, 10_000, 0]
            if chrom_len > 2_000_000
            else [0, chrom_len // 4, chrom_len // 2]
        )
        chosen_start = 0
        if reader.indexed:
            for probe in probes:
                if probe >= chrom_len:
                    continue
                probe_end = min(chrom_len, probe + 2_000)
                region = reader.fetch_region(preferred, probe + 1, probe_end)
                for idx, ch in enumerate(region.sequence):
                    if ch not in ("N", "n"):
                        chosen_start = max(0, probe + idx - 20)
                        break
                else:
                    continue
                break
        start1 = chosen_start + 1
        end1 = min(chrom_len, start1 + window - 1)
        return lengths, f"{preferred}:{start1}-{end1}"


def resolve_reference(
    input_path: str,
    config_path: str,
    mito: bool = False,
    *,
    approved_online_only: Iterable[str] = (),
) -> dict[str, Any]:
    from wgsextract_cli.core.alignment.metadata import get_bam_header
    from wgsextract_cli.core.artifact_facts import index_paths
    from wgsextract_cli.core.config import reload_settings, set_config_path
    from wgsextract_cli.core.dependencies import get_tool_path
    from wgsextract_cli.core.ref_library.assets import (
        header_sequences,
        reference_dict_path,
        reference_fasta_candidates,
        reference_genomes_dir,
        sequence_signature,
    )
    from wgsextract_cli.core.ref_library.download_manifest import verify_if_recorded
    from wgsextract_cli.core.ref_library.models import sequence_lengths
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary, library_roots
    from wgsextract_cli.core.utils import run_command

    set_config_path(config_path)
    reload_settings()
    approvals = OnlineOnlyApprovals(approved_online_only)
    is_cfasta = _is_cfasta_path(input_path)
    is_cram = input_path.lower().endswith(".cram")
    is_alignment = is_cram or input_path.lower().endswith(".bam")
    kind = (
        "cfasta"
        if is_cfasta
        else "cram"
        if is_cram
        else "bam"
        if is_alignment
        else "vcf"
    )
    extra_indexes = (
        [p for p in (f"{input_path}.fai", f"{input_path}.gzi") if Path(p).is_file()]
        if is_cfasta
        else list(index_paths(input_path, kind))
    )
    track_blocked = approvals.unapproved([Path(input_path), *map(Path, extra_indexes)])
    if track_blocked:
        return _online_only_problem(track_blocked, approvals)
    cfasta_locus = ""
    if is_cfasta:
        tool = None
        header = ""
        lengths, cfasta_locus = _cfasta_lengths_and_locus(input_path)
        if not lengths:
            return {"problem": "referenceMissing"}
    else:
        tool = get_tool_path("samtools" if is_alignment else "bcftools")
        if not tool:
            return {"problem": "headerToolMissing"}
        header = (
            get_bam_header(input_path)
            if is_alignment
            else run_command(
                [tool, "view", "-h", input_path], capture_output=True
            ).stdout
        )
        lengths = sequence_lengths(header)
        if not lengths and is_alignment:
            return {"problem": "referenceMissing"}
    library = ReferenceLibrary(
        None,
        md5_sig=sequence_signature(lengths) if lengths else None,
        input_path=input_path,
        skip_full_search=True,
        verify_download=False,
    )
    root = library_roots(None).root
    if not root:
        return {"problem": "referenceMissing"}
    directories = [Path(root), Path(reference_genomes_dir(root))]
    # The CLI can also search beside the input. The viewer serves only installed
    # libraries, and must not let an adjacent reference hide an installed match.
    candidates = list(
        dict.fromkeys(
            [library.fasta]
            + [
                file
                for directory in directories
                for file in reference_fasta_candidates(directory)
            ]
        )
    )
    unverified = False
    # The first skipped candidate's files to approve, if nothing local matches.
    pending: list[Path] = []
    sequences = header_sequences(header)
    if is_cram and any(not row.get("M5") for row in sequences):
        return {"problem": "referenceUnverified"}
    # Never compute a whole-genome dictionary or follow CRAM URs.
    checks_dictionary = any(row.get("M5") for row in sequences)
    if lengths:
        for fasta in candidates:
            if not fasta or not any(
                Path(fasta).resolve().is_relative_to(directory.resolve())
                for directory in directories
            ):
                continue
            installed, blocked = _candidate_index(
                fasta, approvals, dictionary=checks_dictionary
            )
            if installed is None:
                pending = pending or blocked
                continue
            if not all(
                installed.get(name) == length for name, length in lengths.items()
            ):
                continue
            if checks_dictionary:
                dictionary = Path(reference_dict_path(fasta))
                if not dictionary.is_file():
                    unverified = True
                    continue
                if dictionary in blocked:
                    pending = pending or blocked
                    continue
                checksums = {
                    row.get("SN"): row.get("M5", "").lower()
                    for row in header_sequences(dictionary.read_text(encoding="utf-8"))
                }
                if any(
                    row.get("M5") and row["M5"].lower() != checksums.get(row.get("SN"))
                    for row in sequences
                ):
                    continue
            if blocked:
                pending = pending or blocked
                continue
            verify_if_recorded(Path(fasta))
            from viewer_region import choose_initial_locus

            return {
                "fasta": fasta,
                "locus": cfasta_locus
                if is_cfasta and cfasta_locus
                else choose_initial_locus(
                    input_path,
                    fasta,
                    lengths,
                    tool,
                    is_alignment,
                    reflib_root=root,
                    # Approving files never approves optional online-only tables.
                    allow_online_only=False,
                ),
                # Only asked for rCRS-numbered positions, such as haplogroup variants.
                **(
                    {"mitoOrigin": mitochondrial_origin(fasta, lengths)} if mito else {}
                ),
            }
    if not is_alignment and not is_cfasta:
        matched, fallback_pending = _vcf_fallback_fasta(
            input_path, header, lengths, candidates, directories, root, approvals
        )
        pending = pending or fallback_pending
        if matched is not None:
            fasta, installed = matched
            verify_if_recorded(Path(fasta))
            effective_lengths = lengths or installed
            from viewer_region import choose_initial_locus

            return {
                "fasta": fasta,
                "locus": choose_initial_locus(
                    input_path,
                    fasta,
                    effective_lengths,
                    tool,
                    False,
                    reflib_root=root,
                    # Approving files never approves optional online-only tables.
                    allow_online_only=False,
                ),
                **(
                    {"mitoOrigin": mitochondrial_origin(fasta, effective_lengths)}
                    if mito
                    else {}
                ),
            }
    if pending:
        return _online_only_problem(pending, approvals)
    return {"problem": "referenceUnverified" if unverified else "referenceMissing"}


def _read_approved_online_only_file(path: str) -> list[str]:
    """Read approved online-only paths from a private JSON array file."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("approval file must be a regular file")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_APPROVAL_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_APPROVAL_FILE_BYTES:
        raise ValueError("approval file exceeds maximum size")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list) or not all(
        isinstance(item, str) and item and "\x00" not in item for item in data
    ):
        raise ValueError("approval file must contain a JSON array of non-empty paths")
    if len(data) > MAX_APPROVAL_FILE_ENTRIES:
        raise ValueError(
            f"approval file exceeds maximum of {MAX_APPROVAL_FILE_ENTRIES} paths"
        )
    return data


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input")
    parser.add_argument("config")
    parser.add_argument("--mito-origin", action="store_true")
    parser.add_argument(
        "--approved-online-only",
        action="append",
        default=[],
        metavar="PATH",
        help="an online-only file the person was shown and approved; repeatable",
    )
    parser.add_argument(
        "--approved-online-only-file",
        metavar="PATH",
        help="JSON array file of online-only paths the person was shown and approved",
    )
    args = parser.parse_args(argv)
    approved = list(args.approved_online_only)
    if args.approved_online_only_file is not None:
        try:
            approved.extend(
                _read_approved_online_only_file(args.approved_online_only_file)
            )
        except (OSError, ValueError) as exc:
            parser.error(f"invalid --approved-online-only-file: {exc}")
    from viewer_region import CliUpdateRequired

    try:
        response = resolve_reference(
            args.input,
            args.config,
            mito=args.mito_origin,
            approved_online_only=approved,
        )
    except CliUpdateRequired:
        response = {"problem": "cliUpdateRequired"}
    print(_response_text(response))


if __name__ == "__main__":
    main()
