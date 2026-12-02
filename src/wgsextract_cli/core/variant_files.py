import contextlib
import hashlib
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from os import fspath
from pathlib import Path

from wgsextract_cli.core.alignment.metadata import get_bam_header as get_bam_header
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.messages import LOG_MESSAGES
from wgsextract_cli.core.paths import (
    PathInput,
    append_suffix,
    expand_path,
    file_generation,
)
from wgsextract_cli.core.ref_library.resolver import (
    ReferenceLibrary,
    header_contig_lengths,
)
from wgsextract_cli.core.temp_directory import input_scratch_directory

from .utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
    run_command,
)

VCF_SUFFIXES = (".vcf", ".vcf.gz", ".vcf.bgz")


def is_vcf_path(path: PathInput, *, bcf: bool = True) -> bool:
    """Whether ``path`` is named as a plain or bgzipped VCF, or (unless
    ``bcf`` is False) a BCF, ignoring case."""
    suffixes = (*VCF_SUFFIXES, ".bcf") if bcf else VCF_SUFFIXES
    return fspath(path).lower().endswith(suffixes)


def resolve_reference(
    ref_path: PathInput | None,
    md5_sig: str | None,
    input_path: PathInput | None = None,
) -> str | None:
    """Find specific .fa.gz from directory or direct path."""
    lib = ReferenceLibrary(
        ref_path, md5_sig, skip_full_search=True, input_path=input_path
    )
    return lib.fasta or (fspath(ref_path) if ref_path is not None else None)


def verify_paths_exist(paths_dict: Mapping[str, PathInput | None]) -> None:
    """Raise WGSExtractError unless every labelled path exists as a file."""
    problems: list[str] = []
    for label, path in paths_dict.items():
        if not path:
            problems.append(
                LOG_MESSAGES["file_not_found"].format(label=label, path=path)
            )
            continue

        normalized_path = expand_path(path)
        if not Path(normalized_path).exists():
            problems.append(
                LOG_MESSAGES["file_not_found"].format(label=label, path=normalized_path)
            )
        elif Path(normalized_path).is_dir():
            problems.append(
                f"{label} path is a directory, but a file is expected: {normalized_path}"
            )
    if problems:
        raise WGSExtractError("\n".join(problems))


def _same_index_path(first: Path, second: Path) -> bool:
    try:
        return first.samefile(second)
    except FileNotFoundError:
        # A dangling symlink can still be the same directory entry under
        # two spellings. If either entry is absent, compare the path names.
        try:
            return os.path.samestat(first.lstat(), second.lstat())
        except FileNotFoundError:
            return os.path.normcase(first) == os.path.normcase(second)


def _short_index_sibling(vcf: Path, index: Path) -> Path | None:
    """Another compressed VCF that HTSlib could read using this short index."""
    aliases = [
        path
        for path in vcf.parent.iterdir()
        if path.suffix.lower() in {".gz", ".bgz"} and path.is_file()
    ]
    # An alternate spelling on a case-insensitive filesystem is the same
    # directory entry, but a hard link with a different name is not.
    own = next((path for path in aliases if path.name == vcf.name), None)
    if own is None and vcf.is_file():
        own = next(
            (
                path
                for path in aliases
                if path.name.casefold() == vcf.name.casefold() and path.samefile(vcf)
            ),
            None,
        )
    for path in aliases:
        if path is not own and any(
            _same_index_path(index, other)
            for other in (
                path.with_suffix(index.suffix),
                append_suffix(path, index.suffix),
            )
        ):
            return path
    return None


def is_tabix_order_error(stderr: str | None) -> bool:
    """Whether HTSlib reported a position or contig ordering error."""
    return any(
        line.startswith(
            (
                "[E::hts_idx_push] Unsorted positions",
                "[E::hts_idx_push] Chromosome blocks not continuous",
            )
        )
        for line in (stderr or "").splitlines()
    )


def ensure_vcf_indexed(vcf_path: PathInput) -> None:
    """Create an index when missing, or refresh all sidecars if any look stale."""
    vcf = Path(vcf_path)
    if vcf.suffix.lower() not in {".gz", ".bgz"}:
        # We can't index plain VCF easily with tabix
        return

    vcf_mtime = vcf.stat().st_mtime_ns
    indexes: list[tuple[int, Path]] = []
    for ext in (".tbi", ".csi"):
        # HTSlib searches for both sample.vcf.gz.csi and sample.vcf.csi (and
        # likewise for TBI). Inspect all names readers can select.
        for index in (append_suffix(vcf, ext), vcf.with_suffix(ext)):
            try:
                mtime = index.stat().st_mtime_ns
            except FileNotFoundError:
                continue
            if index == vcf.with_suffix(ext) and (
                sibling := _short_index_sibling(vcf, index)
            ):
                raise WGSExtractError(
                    f"{vcf} and {sibling} share the index name {index}. "
                    "Copy the intended VCF without its indexes to a separate "
                    "writable directory and retry."
                )
            indexes.append((mtime, index))
    # Age can trigger a refresh, but doesn't establish whether an index matches.
    if indexes and all(mtime >= vcf_mtime for mtime, _ in indexes):
        return

    # Publish the oldest index last so a partial publication doesn't clear the
    # refresh trigger. Build every required format before publishing any.
    destinations = [index for _, index in sorted(indexes, reverse=True)] or [
        append_suffix(vcf, ".tbi")
    ]
    from wgsextract_cli.core.dependencies import get_tool_path

    tabix = get_tool_path("tabix")
    if tabix is None:
        raise MissingDependencyError("tabix dependency is required to index VCF files.")
    logging.info(LOG_MESSAGES["vcf_indexing"].format(path=vcf_path))
    try:
        with tempfile.TemporaryDirectory(prefix=".wgse-", dir=vcf.parent) as stage:
            staged_vcf = Path(stage, "input.vcf.gz")
            generation = _stage_vcf_for_indexing(vcf.resolve(strict=True), staged_vcf)
            tbi = append_suffix(staged_vcf, ".tbi")
            csi = append_suffix(staged_vcf, ".csi")
            if any(index.suffix == ".tbi" for index in destinations):
                try:
                    run_command(
                        [tabix, "-f", "-p", "vcf", staged_vcf], capture_output=True
                    )
                except subprocess.CalledProcessError as exc:
                    if "cannot be stored in a tbi index" not in (exc.stderr or ""):
                        raise
                    tbi.unlink(missing_ok=True)
            need_csi = not tbi.exists() or any(
                index.suffix == ".csi" for index in destinations
            )
            if need_csi:
                run_command([tabix, "-f", "-C", "-p", "vcf", staged_vcf])
            if file_generation(vcf) != generation:
                raise WGSExtractError(f"VCF changed while indexing {vcf}; retry.")
            published: dict[Path, os.stat_result] = {}
            if need_csi and all(index.suffix != ".csi" for index in destinations):
                destinations.insert(0, append_suffix(vcf, ".csi"))
            try:
                for index in destinations:
                    if index.suffix == ".tbi" and not tbi.exists():
                        index.unlink(missing_ok=True)
                    else:
                        published[index] = _publish_vcf_index(
                            csi if index.suffix == ".csi" else tbi, index, vcf
                        )
            finally:
                _check_published_indexes(vcf, generation, published)
    except MissingDependencyError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        order_hint = (
            " The VCF must be coordinate-sorted; sort it and retry."
            if isinstance(exc, subprocess.CalledProcessError)
            and is_tabix_order_error(exc.stderr)
            else ""
        )
        raise WGSExtractError(
            f"Could not index VCF {vcf}: {exc}.{order_hint} "
            "If the index cannot be written, copy the VCF without its indexes "
            "to a writable directory and retry."
        ) from exc


def _stage_vcf_for_indexing(
    source: Path, staged: Path
) -> tuple[int, int, int, int, int]:
    # tabix writes next to its input. Avoid copying whole genomes when links
    # are available; a Windows account may not be allowed to create symlinks.
    try:
        staged.symlink_to(source)
    except OSError:
        try:
            os.link(source, staged)
        except OSError:
            generation = file_generation(source)
            shutil.copyfile(source, staged)
            return generation
    return file_generation(staged)


def _publish_vcf_index(source: Path, destination: Path, vcf: Path) -> os.stat_result:
    # Keep the staged index available for the other name of the same format.
    duplicate = source.with_name("publish")
    shutil.copy2(source, duplicate)
    try:
        previous_mode = destination.stat().st_mode
    except FileNotFoundError:
        # A new index shouldn't be readable by users who cannot read the VCF.
        duplicate.chmod(stat.S_IMODE(duplicate.stat().st_mode) & vcf.stat().st_mode)
    else:
        duplicate.chmod(stat.S_IMODE(previous_mode))
    identity = duplicate.stat()
    duplicate.replace(destination)
    return identity


def _check_published_indexes(
    vcf: Path,
    generation: tuple[int, int, int, int, int],
    published: Mapping[Path, os.stat_result],
) -> None:
    with contextlib.suppress(FileNotFoundError):
        if file_generation(vcf) == generation:
            return
    # A replacement can retain an older mtime, so the next run must not
    # treat any index we just published as current.
    for index, identity in published.items():
        with contextlib.suppress(FileNotFoundError):
            if os.path.samestat(index.stat(), identity):
                index.unlink()
    raise WGSExtractError(f"VCF changed while indexing {vcf}; retry.")


def publish_indexed_vcf(
    staged: Path, final: Path, verify: Callable[[Path], None] | None = None
) -> Path:
    """Index ``staged``, run ``verify`` on it, and publish it with its index as
    ``final``, retiring indexes a reader could pick up instead; returns the
    published index."""
    from wgsextract_cli.core.atomic_output import publish_output_set
    from wgsextract_cli.core.operation_signals import checkpoint

    # Let the indexer see restrictions the publisher will preserve.
    if final.is_file():
        staged.chmod(staged.stat().st_mode & final.stat().st_mode & 0o777)
    ensure_vcf_indexed(staged)
    if verify is not None:
        verify(staged)
    outputs, obsolete = indexed_vcf_publication(staged, final)
    published = next(iter(outputs.values()))
    publish_output_set(outputs, retire=obsolete, checkpoint=checkpoint)
    return published


def indexed_vcf_publication(
    staged: Path, final: Path
) -> tuple[dict[Path, Path], list[Path]]:
    """Map an indexed VCF into an output set, including obsolete index names."""
    outputs = {}
    obsolete = []
    final_mode = stat.S_IMODE(final.stat().st_mode) if final.is_file() else None
    aliases = [
        alias
        for ext in (".tbi", ".csi")
        if (alias := final.with_suffix(ext)).exists() or alias.is_symlink()
    ]
    for alias in aliases:
        if sibling := _short_index_sibling(final, alias):
            raise WGSExtractError(
                f"Cannot replace {final}: {sibling.name} shares {alias}."
            )
    for ext in (".tbi", ".csi"):
        index = Path(f"{staged}{ext}")
        destination = Path(f"{final}{ext}")
        if index.is_file():
            # The publisher keeps existing modes. New indexes must not reveal
            # positions from a more restrictive VCF they will now describe.
            if not destination.is_file():
                mode = stat.S_IMODE(index.stat().st_mode)
                if final_mode is not None:
                    mode &= final_mode
                for previous in [*aliases, Path(f"{final}.csi"), Path(f"{final}.tbi")]:
                    if previous.is_file():
                        mode &= stat.S_IMODE(previous.stat().st_mode)
                index.chmod(mode)
            outputs[index] = destination
        else:
            obsolete.append(destination)
    if not outputs:
        raise WGSExtractError(f"Indexing did not produce an index for {final}.")
    outputs[staged] = final
    return outputs, [*obsolete, *aliases]


def vcf_text_path(source: str, staged: Path) -> str:
    """Return a VCF text path, decoding BCF to a private BGZF VCF if needed."""
    if not source.lower().endswith(".bcf"):
        return source
    _convert_bcf(Path(expand_path(source)).absolute(), staged)
    return str(staged)


def _convert_bcf(source: Path, staged: Path) -> None:
    run_command(
        ["bcftools", "view", "--no-version", "-Oz", "-o", staged, source],
        capture_output=True,
    )


def ensure_vcf_prepared(
    vcf_path: PathInput | None, workdir: PathInput | None = None
) -> str:
    """Return an indexed BGZF VCF. Convert plain VCF or BCF in run scratch."""
    if not vcf_path:
        raise UsageError("VCF input path is required.")
    vcf_path = expand_path(vcf_path)

    # If it's a BAM or CRAM, don't try to prepare it as a VCF
    if vcf_path.lower().endswith((".bam", ".cram")):
        return vcf_path

    if vcf_path.lower().endswith((".gz", ".bgz")):
        ensure_vcf_indexed(vcf_path)
        return vcf_path

    source = Path(vcf_path).resolve()
    name = Path(vcf_path).name
    bcf = name.lower().endswith(".bcf")
    key = hashlib.sha256(os.fsencode(source) + b"\0" + os.fsencode(name)).hexdigest()
    copies = Path(input_scratch_directory(workdir), f"vcf-{key[:16]}")
    copies.mkdir(exist_ok=True)
    filename = f"{name[:-4]}.vcf.gz" if bcf else f"{name}.gz"
    with build_lock(str(copies / ".prepare.lock")):
        generation = file_generation(source)
        revision = hashlib.sha256(repr(generation).encode("ascii")).hexdigest()[:16]
        destination = copies / revision
        gz_path = destination / filename
        if gz_path.is_file():
            ensure_vcf_indexed(gz_path)
            return str(gz_path)

        with tempfile.TemporaryDirectory(dir=copies, prefix=".prepare-") as work:
            ready = Path(work, "ready")
            ready.mkdir()
            staged = ready / filename
            if bcf:
                logging.info("Converting BCF to VCF: %s", vcf_path)
                _convert_bcf(source, staged)
            else:
                from wgsextract_cli.core.dependencies import get_tool_path

                bgzip = get_tool_path("bgzip")
                if bgzip is None:
                    raise MissingDependencyError(
                        "bgzip dependency is required to compress VCF files."
                    )
                logging.info("Compressing VCF: %s", vcf_path)
                with staged.open("wb") as stream:
                    run_command([bgzip, "-c", source], stdout=stream)
            ensure_vcf_indexed(staged)
            if file_generation(vcf_path) != generation:
                raise WGSExtractError(f"VCF changed while preparing {vcf_path}; retry.")
            # Readers of an earlier generation keep the matching data and index.
            ready.rename(destination)
    return str(gz_path)


def get_vcf_samples(vcf_path: PathInput) -> list[str]:
    """Retrieve sample names from VCF header."""
    try:
        res = run_command(["bcftools", "query", "-l", vcf_path], capture_output=True)
        stdout = str(res.stdout)
        return stdout.strip().split("\n") if stdout.strip() else []
    except (OSError, subprocess.SubprocessError, WGSExtractError):
        return []


def chromosome_aliases(chrom: str) -> tuple[str, ...]:
    """Alias chr prefixes for every contig, including random, unplaced and ALT."""
    if not chrom:
        return ()

    if chrom.startswith("chr"):
        bare = chrom[3:]
    else:
        bare = chrom

    aliases: tuple[str, ...]
    if bare.upper() in {"M", "MT"}:
        aliases = ("chrM", "chrMT", "MT", "M")
    elif chrom.startswith("chr"):
        aliases = (chrom, bare)
    else:
        aliases = (chrom, f"chr{chrom}")

    return tuple(dict.fromkeys(aliases))


def match_chromosome_name(target: str, available: Iterable[str]) -> str | None:
    """Return the alias of ``target`` (e.g. MT -> chrM) present in ``available``."""
    names = set(available)
    return next((alias for alias in chromosome_aliases(target) if alias in names), None)


def check_vcf_build(
    vcf_path: PathInput, lengths: Mapping[str, int], against: str
) -> None:
    """Fail when the VCF's ##contig lengths show a build other than ``against``'s."""
    check_header_build(get_bam_header(vcf_path), lengths, against)


def check_header_build(header: str, lengths: Mapping[str, int], against: str) -> None:
    """Fail when a VCF header's ##contig lengths show a build other than
    ``against``'s."""
    contigs = list(lengths)
    mismatched = [
        f"{name} ({length:,} vs {lengths[other]:,})"
        for name, length in header_contig_lengths(header).items()
        if (other := match_chromosome_name(name, contigs)) and lengths[other] != length
    ]
    if mismatched:
        raise WGSExtractError(
            f"The VCF was called against a different reference than {against}; "
            f"contig lengths differ (VCF vs {against}): "
            + ", ".join(mismatched[:5])
            + (f" and {len(mismatched) - 5} more" if len(mismatched) > 5 else "")
        )


def chromosome_rename_mapping(
    source_chroms: Sequence[str], target_chroms: Sequence[str]
) -> list[tuple[str, str]]:
    """Build bcftools --rename-chrs mappings from source names to target names."""
    targets = {chrom for chrom in target_chroms if chrom}
    target_by_alias: dict[str, str] = {}
    for target in target_chroms:
        if not target:
            continue
        for alias in chromosome_aliases(target):
            target_by_alias.setdefault(alias, target)

    mapping: list[tuple[str, str]] = []
    for source in source_chroms:
        if not source or source in targets:
            continue
        matched_target = target_by_alias.get(source)
        if matched_target and matched_target != source:
            mapping.append((source, matched_target))
    return mapping


def vcf_index_chromosomes(vcf_path: PathInput) -> list[str]:
    """Return contigs listed in a bgzipped VCF index."""
    try:
        res = run_command(["bcftools", "index", "-s", vcf_path], capture_output=True)
    except (OSError, subprocess.SubprocessError) as e:
        logging.debug(f"Could not inspect VCF chromosome index for {vcf_path}: {e}")
        return []
    return [
        line.split("\t", 1)[0]
        for line in (res.stdout or "").splitlines()
        if line.strip()
    ]


def header_attributes(body: str) -> dict[str, str]:
    """``key=value`` pairs of a structured header line's ``<...>`` body, in
    any order; commas and ``=`` inside quoted values don't split it."""
    pairs: dict[str, str] = {}
    key, value, quoted, escaped, in_value = "", "", False, False, False
    for char in body + ",":
        if escaped:
            value += char
            escaped = False
        elif quoted and char == "\\":
            value += char
            escaped = True
        elif char == '"':
            quoted = not quoted
            value += char
        elif char == "," and not quoted:
            pairs.setdefault(key.strip(), value.strip())
            key, value, in_value = "", "", False
        elif char == "=" and not in_value:
            in_value = True
        elif in_value:
            value += char
        else:
            key += char
    return pairs


def vcf_header_chromosomes(header: str) -> list[str]:
    """Declared contig IDs, whether or not their lengths are known."""
    return [
        match.group(1)
        for match in re.finditer(
            r"^##contig=<.*?\bID=([^,>]+)",
            header,
            re.MULTILINE,
        )
    ]


def vcf_chromosomes(vcf_path: PathInput) -> list[str]:
    """All declared and indexed contigs, including those without records."""
    declared = vcf_header_chromosomes(get_bam_header(vcf_path))
    return list(dict.fromkeys([*declared, *vcf_index_chromosomes(vcf_path)]))


def normalize_vcf_chromosomes(
    vcf_path: PathInput | None,
    target_chroms: Sequence[str],
    workdir: PathInput | None = None,
) -> str:
    """
    Ensure VCF chromosome naming (chr1 vs 1) matches the targets.
    Returns path to a temporary normalized VCF (in ``workdir``, default the
    run's temporary work, never the input's folder) if changes were needed.
    """
    if not vcf_path:
        raise WGSExtractError(
            "VCF input path is required for chromosome normalization."
        )
    vcf_path = fspath(vcf_path)

    v_chroms = vcf_chromosomes(vcf_path)
    if not v_chroms:
        logging.warning(f"Chromosome normalization skipped for {vcf_path}.")
        return vcf_path

    mapping = chromosome_rename_mapping(v_chroms, target_chroms)
    if not mapping:
        return vcf_path

    fd, map_file = tempfile.mkstemp(
        suffix=".txt", dir=workdir or input_scratch_directory()
    )
    with os.fdopen(fd, "w", newline="\n") as f:
        f.write("\n".join(f"{source} {target}" for source, target in mapping))

    # Use a unique temporary file for the normalized VCF to avoid collisions.
    # Free the name again so bcftools creates the file with the usual umask
    # permissions rather than mkstemp's 0600, which a final output would keep.
    fd_out, norm_vcf = tempfile.mkstemp(
        suffix=".vcf.gz", dir=workdir or input_scratch_directory()
    )
    os.close(fd_out)
    Path(norm_vcf).unlink()

    logging.info(f"Normalizing chromosomes in {vcf_path}...")
    try:
        run_command(
            [
                "bcftools",
                "annotate",
                "--rename-chrs",
                map_file,
                "-Oz",
                "-o",
                norm_vcf,
                vcf_path,
            ]
        )
        ensure_vcf_indexed(norm_vcf)
        return norm_vcf
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        if Path(norm_vcf).exists():
            Path(norm_vcf).unlink()
        raise WGSExtractError(
            f"Chromosome normalization failed for {vcf_path}: {e}"
        ) from e
    finally:
        Path(map_file).unlink()


def get_chr_name(
    bam_path: PathInput,
    target_chr: str,
    cram_opt: Sequence[str] | PathInput | None = None,
) -> str:
    """
    Dynamically map a target chromosome (like MT or Y) to the specific
    naming convention used in the BAM header (e.g., chrM, MT, M, chrY).
    """
    header = get_bam_header(bam_path, cram_opt)
    sn_names = [
        field[3:]
        for line in header.splitlines()
        if line.startswith("@SQ")
        for field in line.split("\t")
        if field.startswith("SN:")
    ]
    return match_chromosome_name(target_chr, sn_names) or target_chr


def get_vcf_chr_name(vcf_path: PathInput, target_chr: str) -> str:
    """Map a target chromosome (like MT or Y) to the naming used in a VCF index."""
    return (
        match_chromosome_name(target_chr, vcf_index_chromosomes(vcf_path)) or target_chr
    )


def calculate_bam_md5(
    bam_path: PathInput,
    cram_opt: Sequence[str] | PathInput | None = None,
    header: str | None = None,
) -> str:
    """
    Calculates MD5 signature from BAM header @SQ lines.
    It takes SN and LN, upcases SN, sorts ASCII-wise, and hashes.
    If a @CO line with MD5: exists, it returns that instead.
    """
    if header is None:
        header = get_bam_header(bam_path, cram_opt)
    if not header:
        return "00000000000000000000000000000000"

    # Check for embedded MD5 signature in comments or read groups first
    for line in header.splitlines():
        if (line.startswith("@CO") or line.startswith("@RG")) and "MD5:" in line:
            parts = line.split("MD5:")
            if len(parts) > 1:
                sig = parts[1].strip().split()[0]
                if len(sig) == 32:
                    return sig

    sq_lines = [line for line in header.splitlines() if line.startswith("@SQ")]

    bamsq_header: dict[str, str] = {}
    for line in sq_lines:
        sn = None
        ln = None
        for part in line.split("\t"):
            if part.startswith("SN:"):
                sn = part[3:].upper()
            elif part.startswith("LN:"):
                ln = part[3:]
        if sn and ln:
            bamsq_header[sn] = ln

    if not bamsq_header:
        from wgsextract_cli.core.ref_library.models import sequence_lengths

        for name, length in sequence_lengths(header).items():
            bamsq_header[name.upper()] = str(length)

    pseudo_header = ""
    for key in sorted(bamsq_header.keys()):
        pseudo_header += f"SN:{key}\tLN:{bamsq_header[key]}\n"

    md5hash = hashlib.md5(pseudo_header.encode())
    return md5hash.hexdigest()


def is_sorted(
    bam_path: PathInput,
    cram_opt: Sequence[str] | PathInput | None = None,
    header: str | None = None,
) -> bool:
    """Verifies if BAM is coordinate sorted."""
    if header is None:
        header = get_bam_header(bam_path, cram_opt)
    if not header:
        return False
    return header_sort_order(header) == "coordinate"


def header_sort_order(header: str) -> str | None:
    """The @HD line's SO: value (coordinate, queryname, unsorted, unknown), or
    None when the header declares none."""
    for line in header.splitlines():
        if line.startswith("@HD\t"):
            for field in line.split("\t")[1:]:
                if field.startswith("SO:"):
                    return field[3:]
    return None


# Records is_unaligned reads when the header alone can't tell. A file that
# ends within them is decided by them; a longer one only by its index.
UNALIGNED_SAMPLE_RECORDS = 1000


def is_unaligned(
    bam_path: PathInput,
    cram_opt: Sequence[str] | PathInput | None = None,
    header: str | None = None,
) -> bool:
    """Whether the input is an unaligned BAM (uBAM): reads with no alignment,
    queryname-sorted or unsorted with mates interleaved, every record RNAME *
    and POS 0, as GATK's pipelines start from. No file extension says so.

    A header without @SQ lines has no reference to align to. One that kept
    them counts only when it isn't coordinate-sorted and no record is mapped:
    all of them, when the file ends within ``UNALIGNED_SAMPLE_RECORDS``, else
    by its index's counts. An aligned file can start with many unmapped
    reads, so a longer unindexed one is taken as aligned. A coordinate-sorted
    file is a regular BAM, even one holding only unmapped reads (extract
    unmapped). An unreadable header says nothing.
    """
    if header is None:
        header = get_bam_header(bam_path, cram_opt)
    if not header:
        return False
    if not any(line.startswith("@SQ\t") for line in header.splitlines()):
        return True
    if header_sort_order(header) == "coordinate":
        return False
    if isinstance(cram_opt, (str, os.PathLike)):
        cram_opt = ["-T", fspath(cram_opt)]
    head = run_command(
        ["samtools", "head", "-h", "0", "-n", str(UNALIGNED_SAMPLE_RECORDS + 1)]
        + list(cram_opt or [])
        + [fspath(bam_path)],
        capture_output=True,
        check=False,
    )
    if head.returncode != 0:
        return False
    records = [line.split("\t", 4) for line in str(head.stdout).splitlines() if line]
    if not records or not all(
        len(r) > 3 and r[2] == "*" and int(r[1]) & 4 for r in records
    ):
        return False
    if len(records) <= UNALIGNED_SAMPLE_RECORDS:
        return True  # the whole file was read
    return _index_counts_no_mapped(bam_path)


def _index_counts_no_mapped(bam_path: PathInput) -> bool:
    """Whether the alignment's index counts no mapped record; False without one."""
    from wgsextract_cli.core.alignment.samtools_commands import alignment_index

    if alignment_index(bam_path) is None:
        return False
    stats = run_command(
        ["samtools", "idxstats", fspath(bam_path)], capture_output=True, check=False
    )
    if stats.returncode != 0:
        return False
    mapped = [line.split("\t")[2] for line in str(stats.stdout).splitlines() if line]
    return all(count == "0" for count in mapped)


def get_file_version(filepath: PathInput) -> str:
    """Retrieve the format and version of a genomic file using htsfile."""
    try:
        res = run_command(["htsfile", filepath], capture_output=True, check=False)
        if res.returncode == 0:
            # Output format: "path:\tFormat version X sequence data", e.g.
            # "file.cram:\tCRAM version 3.1 sequence data". Split at the tab: a
            # Windows path has a colon of its own (C:\...).
            out = str(res.stdout).strip()
            if ":\t" in out:
                version_info = out.rsplit(":\t", 1)[1].strip()
                # Clean up "sequence data" suffix if present
                version_info = version_info.replace(" sequence data", "")
                return version_info
    except (OSError, subprocess.SubprocessError):
        logging.debug("Could not determine file version with htsfile for %s", filepath)
    return "Unknown"
