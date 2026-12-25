"""Download, verify, validate, and atomically publish prebuilt FASTA sidecars."""

from __future__ import annotations

import bisect
import logging
import re
import struct
import tarfile
import tempfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from wgsextract_cli.core._header_parsing import _parse_sq_line
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.bgzf import (
    RegularFileIdentity,
    VerifiedInputChangedError,
    is_bgzf,
    regular_file_identity,
)
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.download_progress import (
    CancelEvent,
    DownloadCancelled,
    ProgressCallback,
)
from wgsextract_cli.core.errors import NetworkRestricted
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.prebuilt_indexes import SidecarBundlePin
from wgsextract_cli.core.ref_library.assets import (
    reference_dict_path,
    verify_sequence_signature,
)
from wgsextract_cli.core.ref_library.downloads import (
    download_file,
    verify_download_sha256,
)
from wgsextract_cli.core.sidecar_permissions import apply_source_read_mode
from wgsextract_cli.core.utils import WGSExtractError

_MAX_MEMBER_BYTES = 64 * 1024 * 1024
_MAX_BUNDLE_BYTES = 128 * 1024 * 1024
_MAX_FASTA_HEADER_BYTES = 1024 * 1024
_COPY_CHUNK = 64 * 1024
_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_REQUIRED_ROLES = frozenset({".fai", ".gzi", ".dict"})


@dataclass(frozen=True, slots=True)
class ExtractedSidecars:
    """Staged sidecar files extracted from a verified bundle."""

    fai: Path
    gzi: Path
    dict_file: Path


@dataclass(frozen=True, slots=True)
class _FaiEntry:
    """Parsed row from a FASTA ``.fai`` index."""

    name: str
    length: int
    offset: int
    linebases: int
    linewidth: int


@dataclass(frozen=True, slots=True)
class _BgzfBlock:
    """Validated non-empty BGZF block span in a FASTA file."""

    comp_offset: int
    comp_size: int
    uncomp_offset: int
    uncomp_size: int


def _bgzf_block_size(header: bytes) -> int | None:
    """Return total compressed block size (``BSIZE + 1``) for a BGZF header, or None."""
    if len(header) < 12 or header[:4] != b"\x1f\x8b\x08\x04":
        return None
    xlen = struct.unpack("<H", header[10:12])[0]
    if len(header) < 12 + xlen:
        return None
    extra = header[12 : 12 + xlen]
    pos = 0
    while pos + 4 <= len(extra):
        si1, si2, slen = (
            extra[pos],
            extra[pos + 1],
            struct.unpack("<H", extra[pos + 2 : pos + 4])[0],
        )
        pos += 4
        if pos + slen > len(extra):
            return None
        if si1 == ord("B") and si2 == ord("C") and slen == 2:
            bsize = int(struct.unpack("<H", extra[pos : pos + 2])[0])
            return bsize + 1
        pos += slen
    return None


def _role_for_member_name(name: str) -> str:
    """Validate an archive member name is a safe flat sidecar filename and return its role."""
    if not name or "\\" in name or "\x00" in name:
        raise WGSExtractError(f"Unsafe sidecar archive member name: {name!r}")
    normalized = name[2:] if name.startswith("./") else name
    posix = PurePosixPath(normalized)
    if posix.is_absolute() or len(posix.parts) != 1:
        raise WGSExtractError(f"Sidecar archive member must be a flat file: {name!r}")
    leaf = posix.parts[0]
    if leaf in {"", ".", ".."} or leaf.startswith("."):
        raise WGSExtractError(f"Invalid sidecar archive member name: {name!r}")
    lowered = leaf.lower()
    for role in (".fai", ".gzi", ".dict"):
        if lowered.endswith(role):
            return role
    raise WGSExtractError(f"Unexpected file in sidecar archive: {name!r}")


def extract_sidecar_bundle(archive_path: Path, dest_dir: Path) -> ExtractedSidecars:
    """Safely extract ``.fai``, ``.gzi``, and ``.dict`` from ``archive_path`` into ``dest_dir``."""
    extracted: dict[str, Path] = {}
    total_bytes = 0
    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            for member in archive.getmembers():
                if not member.isfile():
                    raise WGSExtractError(
                        f"Sidecar archive contains non-regular entry: {member.name!r}"
                    )
                role = _role_for_member_name(member.name)
                if role in extracted:
                    raise WGSExtractError(
                        f"Sidecar archive contains duplicate {role} entry."
                    )
                if member.size < 0 or member.size > _MAX_MEMBER_BYTES:
                    raise WGSExtractError(
                        f"Sidecar archive entry {member.name!r} exceeds size limit."
                    )
                stream = archive.extractfile(member)
                if stream is None:
                    raise WGSExtractError(
                        f"Could not read sidecar archive entry {member.name!r}."
                    )
                out_path = dest_dir / f"staged{role}"
                written = 0
                with stream, out_path.open("wb") as out_fh:
                    while chunk := stream.read(_COPY_CHUNK):
                        written += len(chunk)
                        total_bytes += len(chunk)
                        if (
                            written > _MAX_MEMBER_BYTES
                            or total_bytes > _MAX_BUNDLE_BYTES
                        ):
                            raise WGSExtractError(
                                f"Sidecar archive entry {member.name!r} exceeds size limit."
                            )
                        out_fh.write(chunk)
                if written == 0:
                    raise WGSExtractError(
                        f"Sidecar archive entry {member.name!r} is empty."
                    )
                extracted[role] = out_path
    except (OSError, tarfile.TarError, EOFError) as exc:
        raise WGSExtractError(
            f"Corrupt sidecar archive {archive_path.name}: {exc}"
        ) from exc

    missing = _REQUIRED_ROLES - extracted.keys()
    if missing:
        raise WGSExtractError(
            f"Sidecar archive is missing required files: {', '.join(sorted(missing))}."
        )
    return ExtractedSidecars(
        fai=extracted[".fai"],
        gzi=extracted[".gzi"],
        dict_file=extracted[".dict"],
    )


def _parse_fai_strict(fai_path: Path) -> list[_FaiEntry]:
    """Parse and strictly validate a ``.fai`` file."""
    try:
        text = fai_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WGSExtractError(f"Unreadable .fai sidecar: {exc}") from exc
    entries: list[_FaiEntry] = []
    seen: set[str] = set()
    for lineno, line in enumerate(text.splitlines(), start=1):
        parts = line.split("\t")
        if len(parts) != 5:
            raise WGSExtractError(
                f"Malformed .fai sidecar on line {lineno}: expected 5 columns."
            )
        name = parts[0]
        try:
            length, offset, linebases, linewidth = (int(v) for v in parts[1:])
        except ValueError as exc:
            raise WGSExtractError(
                f"Non-integer fields in .fai sidecar on line {lineno}."
            ) from exc
        if (
            not name
            or name in seen
            or length <= 0
            or offset < 0
            or linebases <= 0
            or linewidth - linebases not in {1, 2}
        ):
            raise WGSExtractError(f"Invalid .fai sidecar entry on line {lineno}.")
        seen.add(name)
        entries.append(
            _FaiEntry(
                name=name,
                length=length,
                offset=offset,
                linebases=linebases,
                linewidth=linewidth,
            )
        )
    if not entries:
        raise WGSExtractError("Empty .fai sidecar.")
    return entries


def _parse_dict_strict(dict_path: Path) -> dict[str, int]:
    """Parse and validate a ``.dict`` file, returning ``{SN: LN}``."""
    try:
        text = dict_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WGSExtractError(f"Unreadable .dict sidecar: {exc}") from exc
    lengths: dict[str, int] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line:
            continue
        if line.startswith("@HD\t"):
            continue
        if line.startswith("@SQ\t"):
            parsed = _parse_sq_line(line)
            if parsed is None:
                raise WGSExtractError(f"Malformed @SQ line {lineno} in .dict sidecar.")
            name = parsed.get("SN", "")
            ln_raw = parsed.get("LN", "")
            m5 = parsed.get("M5", "")
            if not name or name in lengths or not ln_raw.isdigit() or int(ln_raw) <= 0:
                raise WGSExtractError(
                    f"Invalid @SQ entry on line {lineno} in .dict sidecar."
                )
            if not _MD5_RE.fullmatch(m5):
                raise WGSExtractError(
                    f"Missing or invalid M5 digest on line {lineno} in .dict sidecar."
                )
            lengths[name] = int(ln_raw)
        else:
            raise WGSExtractError(
                f"Unexpected record on line {lineno} in .dict sidecar."
            )
    if not lengths:
        raise WGSExtractError("Empty .dict sidecar (no @SQ records).")
    return lengths


def _validate_gzi_for_fasta(
    gzi_path: Path, fasta_path: Path
) -> tuple[list[_BgzfBlock], int]:
    """Validate binary ``.gzi`` structure and BGZF block offsets against ``fasta_path``.

    Returns ``(non_empty_blocks, total_uncompressed_bytes)`` for subsequent
    random-access ``.fai`` offset and line-geometry verification.
    """
    raw = gzi_path.read_bytes()
    if len(raw) < 8:
        raise WGSExtractError("Truncated .gzi sidecar.")
    num_entries = struct.unpack_from("<Q", raw, 0)[0]
    if len(raw) != 8 + 16 * num_entries:
        raise WGSExtractError(
            f"Corrupt .gzi sidecar length ({len(raw)} bytes for {num_entries} entries)."
        )
    fasta_size = fasta_path.stat().st_size
    entries: list[tuple[int, int]] = []
    prev_comp = 0
    prev_uncomp = 0
    for idx in range(num_entries):
        comp_off, uncomp_off = struct.unpack_from("<QQ", raw, 8 + 16 * idx)
        if comp_off <= prev_comp or comp_off >= fasta_size or uncomp_off <= prev_uncomp:
            raise WGSExtractError(
                f"Invalid .gzi offset entry {idx} for {fasta_path.name}."
            )
        entries.append((comp_off, uncomp_off))
        prev_comp, prev_uncomp = comp_off, uncomp_off

    # Walk BGZF block headers and 4-byte ISIZE trailers to verify every
    # compressed block boundary and cumulative uncompressed offset in .gzi.
    blocks: list[_BgzfBlock] = []
    entry_idx = 0
    pos = 0
    cum_uncomp = 0
    with reference_read(fasta_path), fasta_path.open("rb") as fh:
        while pos < fasta_size:
            fh.seek(pos)
            # BGZF header is 12 fixed bytes + XLEN (typically 6 bytes -> 18 bytes).
            prefix = fh.read(12)
            if len(prefix) < 12:
                raise WGSExtractError(
                    f"Truncated BGZF header at offset {pos} in {fasta_path.name}."
                )
            xlen = struct.unpack("<H", prefix[10:12])[0]
            block_size = _bgzf_block_size(prefix + fh.read(xlen))
            if block_size is None or block_size < 26 or pos + block_size > fasta_size:
                raise WGSExtractError(
                    f"Invalid BGZF block at offset {pos} in {fasta_path.name}."
                )
            fh.seek(pos + block_size - 4)
            trailer = fh.read(4)
            if len(trailer) != 4:
                raise WGSExtractError(
                    f"Truncated BGZF trailer at offset {pos} in {fasta_path.name}."
                )
            isize = int(struct.unpack("<I", trailer)[0])
            if isize > 0:
                if pos > 0:
                    if entry_idx >= num_entries:
                        raise WGSExtractError(
                            f".gzi sidecar is missing block offset ({pos}, {cum_uncomp}) "
                            f"for {fasta_path.name}."
                        )
                    expected_comp, expected_uncomp = entries[entry_idx]
                    if expected_comp != pos or expected_uncomp != cum_uncomp:
                        raise WGSExtractError(
                            f".gzi entry {entry_idx} mismatch for {fasta_path.name}: "
                            f"got ({expected_comp}, {expected_uncomp}), "
                            f"expected ({pos}, {cum_uncomp})."
                        )
                    entry_idx += 1
                blocks.append(
                    _BgzfBlock(
                        comp_offset=pos,
                        comp_size=block_size,
                        uncomp_offset=cum_uncomp,
                        uncomp_size=isize,
                    )
                )
            pos += block_size
            cum_uncomp += isize
    if entry_idx != num_entries:
        raise WGSExtractError(
            f".gzi sidecar has {num_entries} entries, expected {entry_idx} "
            f"for {fasta_path.name}."
        )
    return blocks, cum_uncomp


def _validate_fai_against_fasta(
    fasta_path: Path,
    fai_entries: list[_FaiEntry],
    blocks: list[_BgzfBlock],
    total_uncomp: int,
) -> None:
    """Validate ``.fai`` sequence offsets and line geometry against ``fasta_path``."""
    if not blocks or total_uncomp <= 0:
        raise WGSExtractError(
            f"{fasta_path.name} contains no uncompressed sequence data."
        )
    block_starts = [block.uncomp_offset for block in blocks]
    cached_idx = -1
    cached_bytes = b""

    with reference_read(fasta_path), fasta_path.open("rb") as fh:

        def read_uncomp(start: int, count: int) -> bytes:
            nonlocal cached_idx, cached_bytes
            if count == 0:
                return b""
            if start < 0 or count < 0 or start + count > total_uncomp:
                raise WGSExtractError(
                    f".fai offset range [{start}, {start + count}) exceeds "
                    f"uncompressed FASTA size ({total_uncomp}) for {fasta_path.name}."
                )
            out = bytearray()
            cursor = start
            remaining = count
            while remaining > 0:
                idx = bisect.bisect_right(block_starts, cursor) - 1
                if idx < 0:
                    raise WGSExtractError(
                        f"Could not locate BGZF block for uncompressed offset {cursor} "
                        f"in {fasta_path.name}."
                    )
                block = blocks[idx]
                if idx != cached_idx:
                    fh.seek(block.comp_offset)
                    raw_block = fh.read(block.comp_size)
                    try:
                        decompressed = zlib.decompress(raw_block, 16 + zlib.MAX_WBITS)
                    except zlib.error as exc:
                        raise WGSExtractError(
                            f"Corrupt BGZF block at {block.comp_offset} in {fasta_path.name}: {exc}"
                        ) from exc
                    if len(decompressed) != block.uncomp_size:
                        raise WGSExtractError(
                            f"BGZF block uncompressed length mismatch at {block.comp_offset} "
                            f"in {fasta_path.name}."
                        )
                    cached_idx = idx
                    cached_bytes = decompressed
                offset_in_block = cursor - block.uncomp_offset
                take = min(remaining, len(cached_bytes) - offset_in_block)
                if take <= 0:
                    raise WGSExtractError(
                        f"Unexpected BGZF block boundary at offset {cursor} in {fasta_path.name}."
                    )
                out.extend(cached_bytes[offset_in_block : offset_in_block + take])
                cursor += take
                remaining -= take
            return bytes(out)

        def _has_non_base_marker(chunk: bytes) -> bool:
            return b"\n" in chunk or b"\r" in chunk or b">" in chunk

        prev_end = 0
        for entry in fai_entries:
            nl = b"\r\n" if entry.linewidth - entry.linebases == 2 else b"\n"
            nl_len = len(nl)
            header_len = entry.offset - prev_end
            if header_len <= 0 or header_len > _MAX_FASTA_HEADER_BYTES:
                raise WGSExtractError(
                    f".fai offset {entry.offset} for {entry.name!r} does not follow "
                    f"the preceding contig in {fasta_path.name}."
                )
            header_bytes = read_uncomp(prev_end, header_len)
            stripped_leading = header_bytes.lstrip(b"\r\n")
            if (
                not stripped_leading.startswith(b">")
                or not stripped_leading.endswith(b"\n")
                or b"\n" in stripped_leading[:-1]
            ):
                raise WGSExtractError(
                    f".fai offset {entry.offset} for {entry.name!r} does not immediately "
                    f"follow a FASTA header line in {fasta_path.name}."
                )
            header_tokens = stripped_leading[1:].rstrip(b"\r\n").split(None, 1)
            if not header_tokens or header_tokens[0] != entry.name.encode("utf-8"):
                raise WGSExtractError(
                    f".fai contig {entry.name!r} at offset {entry.offset} does not match "
                    f"FASTA header in {fasta_path.name}."
                )

            full_lines, rem = divmod(entry.length, entry.linebases)
            seq_bytes = (
                full_lines * entry.linewidth + rem
                if rem
                else (full_lines - 1) * entry.linewidth + entry.linebases
            )
            seq_end = entry.offset + seq_bytes
            if seq_end > total_uncomp:
                raise WGSExtractError(
                    f".fai sequence range for {entry.name!r} exceeds uncompressed "
                    f"size of {fasta_path.name}."
                )

            first_line_len = min(entry.length, entry.linebases)
            if _has_non_base_marker(read_uncomp(entry.offset, first_line_len)):
                raise WGSExtractError(
                    f".fai linebases ({entry.linebases}) or offset ({entry.offset}) "
                    f"does not match sequence line 1 for {entry.name!r} in {fasta_path.name}."
                )
            if entry.length > entry.linebases:
                if read_uncomp(entry.offset + entry.linebases, nl_len) != nl:
                    raise WGSExtractError(
                        f".fai linewidth ({entry.linewidth}) does not match line 1 "
                        f"terminator for {entry.name!r} in {fasta_path.name}."
                    )
                if _has_non_base_marker(read_uncomp(entry.offset + entry.linewidth, 1)):
                    raise WGSExtractError(
                        f".fai linewidth ({entry.linewidth}) does not align to line 2 "
                        f"for {entry.name!r} in {fasta_path.name}."
                    )
                last_line_len = rem if rem else entry.linebases
                last_line_start = seq_end - last_line_len
                if read_uncomp(last_line_start - nl_len, nl_len) != nl:
                    raise WGSExtractError(
                        f".fai geometry does not align before the final sequence line "
                        f"of {entry.name!r} in {fasta_path.name}."
                    )
                if _has_non_base_marker(read_uncomp(last_line_start, last_line_len)):
                    raise WGSExtractError(
                        f".fai geometry does not match the final sequence line "
                        f"of {entry.name!r} in {fasta_path.name}."
                    )

            if seq_end < total_uncomp:
                if read_uncomp(seq_end, nl_len) != nl:
                    raise WGSExtractError(
                        f".fai sequence end for {entry.name!r} does not align to a "
                        f"line terminator in {fasta_path.name}."
                    )
                prev_end = seq_end + nl_len
            else:
                prev_end = total_uncomp

        if prev_end < total_uncomp:
            trailing_len = total_uncomp - prev_end
            if (
                trailing_len > _MAX_FASTA_HEADER_BYTES
                or read_uncomp(prev_end, trailing_len).strip(b"\r\n") != b""
            ):
                raise WGSExtractError(
                    f".fai does not cover trailing sequence data in {fasta_path.name}."
                )


def validate_sidecars_for_fasta(
    fasta_path: Path,
    *,
    fai_path: Path,
    gzi_path: Path,
    dict_path: Path,
    expected_signature: str | None = None,
    expected_sn_count: int | None = None,
) -> dict[str, int]:
    """Validate that staged ``.fai``, ``.gzi``, and ``.dict`` match ``fasta_path``."""
    if not fasta_path.is_file() or not is_bgzf(str(fasta_path)):
        raise WGSExtractError(f"{fasta_path.name} is not an intact BGZF FASTA.")
    fai_entries = _parse_fai_strict(fai_path)
    fai_lengths = {entry.name: entry.length for entry in fai_entries}
    if expected_sn_count is not None and len(fai_lengths) != expected_sn_count:
        raise WGSExtractError(
            f".fai sidecar has {len(fai_lengths)} contigs, expected {expected_sn_count}."
        )
    if expected_signature:
        verify_sequence_signature(fasta_path.name, fai_lengths, expected_signature)
    dict_lengths = _parse_dict_strict(dict_path)
    if list(dict_lengths.items()) != list(fai_lengths.items()):
        raise WGSExtractError(
            f".dict sidecar contigs do not match .fai for {fasta_path.name}."
        )
    blocks, total_uncomp = _validate_gzi_for_fasta(gzi_path, fasta_path)
    _validate_fai_against_fasta(fasta_path, fai_entries, blocks, total_uncomp)
    return fai_lengths


def _check_fasta_identity(
    fasta_path: Path, expected_identity: RegularFileIdentity | None
) -> None:
    if expected_identity is None:
        return
    with reference_read(fasta_path):
        if regular_file_identity(fasta_path) != expected_identity:
            raise VerifiedInputChangedError(
                f"Reference file identity changed: {fasta_path}"
            )


def install_prebuilt_sidecars(
    fasta_path: str | Path,
    pin: SidecarBundlePin,
    *,
    expected_signature: str | None = None,
    expected_sn_count: int | None = None,
    expected_identity: RegularFileIdentity | None = None,
    progress_callback: ProgressCallback | None = None,
    cancel_event: CancelEvent | None = None,
    status_callback: Callable[[str], None] | None = None,
    downloader: Callable[..., bool] | None = None,
) -> bool:
    """Download, SHA-256 verify, validate, and atomically publish prebuilt sidecars.

    Returns True when all three sidecars (``.fai``, ``.gzi``, ``.dict``) were
    installed and verified. Returns False on download, verification, or
    validation failure so the caller can fall back to local generation.
    Propagates ``OnlineOnlyError`` and ``VerifiedInputChangedError``.
    """
    fasta = Path(fasta_path)
    fetch = downloader or download_file
    if status_callback:
        status_callback("Processing: Downloading prebuilt FASTA sidecars...")
    logging.info("Downloading prebuilt FASTA sidecars for %s...", fasta.name)

    def checkpoint() -> None:
        if cancel_event and cancel_event.is_set():
            raise DownloadCancelled(f"Sidecar installation cancelled for {fasta.name}.")

    def finalize() -> None:
        checkpoint()
        _check_fasta_identity(fasta, expected_identity)

    try:
        with tempfile.TemporaryDirectory(
            dir=fasta.parent, prefix=".wgse_sidecars_"
        ) as work:
            work_dir = Path(work)
            archive_path = work_dir / f"{fasta.name}.sidecars.tar.gz"
            ok = fetch(
                pin.url,
                str(archive_path),
                progress_callback,
                cancel_event,
                expected_sha256=pin.sha256,
                large=False,
            )
            if cancel_event and cancel_event.is_set():
                return False
            if not ok or not archive_path.is_file():
                logging.warning(
                    "Prebuilt FASTA sidecars unavailable for %s; generating locally.",
                    fasta.name,
                )
                return False
            if not verify_download_sha256(str(archive_path), pin.sha256):
                logging.warning(
                    "Prebuilt FASTA sidecars failed SHA-256 verification for %s; "
                    "generating locally.",
                    fasta.name,
                )
                return False
            checkpoint()
            extracted = extract_sidecar_bundle(archive_path, work_dir)
            _check_fasta_identity(fasta, expected_identity)
            validate_sidecars_for_fasta(
                fasta,
                fai_path=extracted.fai,
                gzi_path=extracted.gzi,
                dict_path=extracted.dict_file,
                expected_signature=expected_signature,
                expected_sn_count=expected_sn_count,
            )
            for staged in (extracted.dict_file, extracted.gzi, extracted.fai):
                apply_source_read_mode(staged, fasta)
            # Publish .fai last so readers never observe an installed .fai
            # without its companion .dict and .gzi already in place.
            outputs = {
                extracted.dict_file: Path(reference_dict_path(fasta)),
                extracted.gzi: Path(f"{fasta}.gzi"),
                extracted.fai: Path(f"{fasta}.fai"),
            }
            publish_output_set(outputs, checkpoint=checkpoint, finalize=finalize)
            logging.info("Installed prebuilt FASTA sidecars for %s.", fasta.name)
            return True
    except (OnlineOnlyError, VerifiedInputChangedError):
        raise
    except DownloadCancelled:
        return False
    except (NetworkRestricted, OSError, WGSExtractError) as exc:
        if cancel_event and cancel_event.is_set():
            return False
        logging.warning(
            "Prebuilt FASTA sidecars failed for %s (%s); generating locally.",
            fasta.name,
            exc,
        )
        return False
