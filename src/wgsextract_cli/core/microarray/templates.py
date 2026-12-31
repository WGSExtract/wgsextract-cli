"""Chip-template (vendor) export and the hg38 to hg19 CombinedKit liftover.

Provenance: the vendor-format export, chromosome ordering and liftover are
modified ports of WGS Extract v4 ``program/aconv.py`` and
``program/hg38tohg19.py`` (release v44.2, 28 Feb 2023), Copyright (C)
2018-2020 City Farmer and Copyright (C) 2020-2022 Randy Harr, licensed under
the GNU GPL version 3 or later. WGS Extract CLI contributors modified them from
2026-03-02 (see the git history): zero-based liftover coordinates, strand
complementing, rejection of ambiguous placements, rCRS mtDNA kept unlifted,
template corrections and quality-gated no-calls. The modified work stays under
GPL-3.0-or-later; see NOTICE and docs/migrating-from-v4.md.
"""

import contextlib
import functools
import gzip
import io
import itertools
import logging
import os
import shutil
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TextIO

from pyliftover import LiftOver

from wgsextract_cli.core import execution_context, online_only
from wgsextract_cli.core.chromosomes import chromosome_name, strip_chr_prefix
from wgsextract_cli.core.chromosomes import vendor_chrom as vendor_chrom
from wgsextract_cli.core.microarray.coordinates import (
    LiftoverCounts,
    project_coordinates,
    sole_placement,
)
from wgsextract_cli.core.microarray.formats import (
    COMBINED_V3_FORMAT,
    COMBINED_V3_TEMPLATES,
    TemplateFormat,
    is_superseded_classic_body,
)

# Re-exported: most callers find template formats here.
from wgsextract_cli.core.microarray.formats import (
    get_template_format as get_template_format,
)
from wgsextract_cli.core.microarray.identity import MicroarrayIdentity, resolve_rsid
from wgsextract_cli.core.par_regions import is_par_x
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.utils import WGSExtractError

TemplateSearchPath = str | os.PathLike[str]
TemplateSearchInput = TemplateSearchPath | Sequence[TemplateSearchPath | None] | None
_TEMPLATE_SEARCH_PARENT_LIMIT = 3


_COMPLEMENT = str.maketrans("ACGTacgt", "TGCAtgca")


def sort_alleles(genotype: str) -> str:
    """A two-allele call in alphabetical order (AG, never GA), as 23andMe,
    MyHeritage and upstream WGS Extract write them."""
    return "".join(sorted(genotype)) if len(genotype) == 2 else genotype


def chr_to_int(chrom: str | int) -> int:
    """
    Converts chromosome name to an integer for sorting.
    M/MT -> 23, X -> 24, Y -> 25.
    Ported from WGS Extract v4 program/aconv.py chrconv().
    """
    c = strip_chr_prefix(str(chrom).upper(), ignore_case=True)
    if c == "M" or c == "MT":
        return 23
    if c == "X":
        return 24
    if c == "Y":
        return 25
    try:
        return int(c)
    except ValueError:
        return 99  # Unknown


_RCRS_LENGTH = 16569
_PACKAGED_TEMPLATES = (
    Path(__file__).resolve().parents[2] / "assets" / "microarray" / "raw_file_templates"
)
# Corrected positions of markers that vendors' templates misplace.
CORRECTIONS_TABLE = _PACKAGED_TEMPLATES / "corrections.tsv"


def _chrom_for_liftover(chrom: str) -> str:
    return chromosome_name(vendor_chrom(chrom), prefixed=True)


def _chrom_from_liftover(chrom: str) -> str:
    return chromosome_name(chrom, prefixed=False)


def _iter_template_search_dirs(templates_dir: TemplateSearchInput) -> Iterator[str]:
    if not templates_dir:
        return
    if isinstance(templates_dir, (str, os.PathLike)):
        templates_dir = (templates_dir,)
    yield from (os.fspath(path) for path in templates_dir if path)


def _resolve_templates_roots(templates_dir: TemplateSearchInput) -> list[str]:
    """Resolve raw_file_templates roots from reference directories or nearby parents.

    Searches the provided directories plus a small number of parent directories
    for sibling ``microarray/raw_file_templates`` or ``raw_file_templates``
    directories. The bounded walk finds the reference-library layout without
    accidentally selecting unrelated templates from high-level filesystem roots.
    """
    roots: list[str] = []
    visited_dirs: set[str] = set()
    seen_roots: set[str] = set()

    for search_dir in _iter_template_search_dirs(templates_dir):
        current = str(absolute_path(search_dir))

        for _ in range(_TEMPLATE_SEARCH_PARENT_LIMIT + 1):
            if not current or current in visited_dirs:
                break
            visited_dirs.add(current)

            candidates = [
                str(Path(current, "microarray", "raw_file_templates")),
                str(Path(current, "raw_file_templates")),
            ]
            if Path(current.rstrip(os.sep)).name == "raw_file_templates":
                candidates.insert(0, current)

            for candidate in candidates:
                candidate = str(absolute_path(candidate))
                if Path(candidate).is_dir() and candidate not in seen_roots:
                    roots.append(candidate)
                    seen_roots.add(candidate)

            parent = str(Path(current).parent)
            if parent == current:
                break
            current = parent

    return roots


def _template_body_paths(
    templates_root: str, format_name: str, fmt_info: TemplateFormat
) -> list[str]:
    body_templates = []
    for i in range(1, fmt_info["parts"] + 1):
        part_suffix = f"_{i}" if fmt_info["parts"] > 1 else ""
        template_name = f"{format_name}{part_suffix}{fmt_info['suffix']}"
        path = Path(templates_root, "body", template_name)
        # Templates shipped with the CLI are gzipped, most as a delta against
        # another shipped template (see assets/microarray).
        candidates = (path.with_name(path.name + ext) for ext in DELTA_EXTENSIONS)
        body_templates.append(str(next((p for p in candidates if p.exists()), path)))
    return body_templates


# A delta body names a shipped base template, then rebuilds the template's rows
# from it in order: "=N" copies the base's next N rows, "-N" skips them, and
# "+ID<TAB>chromosome<TAB>position" inserts a row.
DELTA_SUFFIX = ".delta.gz"
DELTA_EXTENSIONS = (".gz", DELTA_SUFFIX)


# Stream template bodies and delta bases line-by-line by default so callers
# outside the memory-budgeted template_id_cache scope (such as vendor export
# and target collection) never materialize whole decompressed templates.
_STREAM_TEMPLATE_BODIES: ContextVar[bool] = ContextVar(
    "stream_template_bodies", default=True
)


@contextlib.contextmanager
def stream_template_bodies(enabled: bool = True) -> Iterator[None]:
    """Select incremental streaming vs bulk template body decoding in this scope."""
    token = _STREAM_TEMPLATE_BODIES.set(enabled)
    try:
        yield
    finally:
        _STREAM_TEMPLATE_BODIES.reset(token)


def _open_template(path: str) -> TextIO:
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8")
    return open(path, encoding="utf-8")


def _read_template_text(path: str) -> str:
    if path.endswith(".gz"):
        with open(path, "rb") as f:
            return gzip.decompress(f.read()).decode("utf-8")
    with open(path, encoding="utf-8") as f:
        return f.read()


# A delta's base may itself be a delta, this many deep.
_MAX_DELTA_DEPTH = 4


def _parse_body_line(line: str, api_order: bool) -> tuple[str, str, str] | None:
    line = line.strip().replace('"', "")
    if not line or line[0] == "#":
        return None
    commas = line.count(",")
    parts = line.split("," if commas and commas > line.count("\t") else "\t", 3)
    if len(parts) < 3:
        return None
    if api_order:
        # This template is chrom (chr1), position, rsID.
        return parts[2], _chrom_from_liftover(parts[0]), parts[1]
    return parts[0], parts[1], parts[2]


def _body_rows(
    format_name: str, path: str, depth: int = 0, *, stream: bool = False
) -> Iterator[tuple[str, str, str]]:
    """A template body's rows as stored, before corrections."""
    if path.endswith(DELTA_SUFFIX):
        if depth >= _MAX_DELTA_DEPTH:
            raise WGSExtractError(f"Template delta {path} nests too deep.")
        yield from _delta_rows(path, depth, stream=stream)
        return
    api_order = format_name == "23andMe_SNPs_API"
    if stream:
        with _open_template(path) as f:
            for line in f:
                parsed = _parse_body_line(line, api_order)
                if parsed is not None:
                    yield parsed
        return
    text = _read_template_text(path)
    lines = text.splitlines()
    if not api_order and '"' not in text and "," not in text and text.isascii():
        for line in lines:
            if not line:
                continue
            if line[0] <= " " or line[-1] <= " ":
                line = line.strip()
                if not line:
                    continue
            if line[0] == "#":
                continue
            parts = line.split("\t", 3)
            if len(parts) >= 3:
                yield parts[0], parts[1], parts[2]
        return
    for line in lines:
        parsed = _parse_body_line(line, api_order)
        if parsed is not None:
            yield parsed


def _delta_base_path(
    delta_path: str | Path, base_name: str, base_info: TemplateFormat
) -> Path:
    """Resolve a delta template's base beside the delta first, else in the CLI's
    packaged templates."""
    local_root = Path(delta_path).parent.parent
    (local,) = _template_body_paths(str(local_root), base_name, base_info)
    if Path(local).exists():
        return Path(local)
    (packaged,) = _template_body_paths(str(_PACKAGED_TEMPLATES), base_name, base_info)
    return Path(packaged)


def _may_read_template_body(path: str) -> bool:
    return online_only.may_read(path) and not (
        online_only.guards_reference_reads()
        and execution_context.is_unapproved_online_only(path)
    )


def delta_bases(path: str | Path) -> list[Path]:
    """The base bodies a delta body is decoded from, nearest first, so a
    change to any of them makes what was built from it stale."""
    bases: list[Path] = []
    current = str(path)
    while current.endswith(DELTA_SUFFIX) and len(bases) < _MAX_DELTA_DEPTH:
        if not _may_read_template_body(current):
            break
        try:
            with gzip.open(current, "rt", encoding="utf-8") as f:
                header = f.readline().rstrip("\n").split("\t")
        except OSError:
            break
        info = get_template_format(header[-1]) if header[0] == "#base" else None
        if len(header) != 2 or info is None or info["parts"] != 1:
            break
        base_path = _delta_base_path(current, header[1], info)
        current = str(base_path)
        bases.append(base_path)
    return bases


def _delta_rows(
    path: str, depth: int, *, stream: bool = False
) -> Iterator[tuple[str, str, str]]:
    if stream:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            header = f.readline().rstrip("\r\n").split("\t")
            base_info = get_template_format(header[-1]) if len(header) == 2 else None
            if header[0] != "#base" or base_info is None or base_info["parts"] != 1:
                raise WGSExtractError(f"Template delta {path} names no shipped base.")
            base_path = _delta_base_path(path, header[1], base_info)
            if not base_path.exists():
                raise WGSExtractError(
                    f"Template delta {path}: base {header[1]} missing."
                )
            base = _body_rows(header[1], str(base_path), depth + 1, stream=True)
            for line in f:
                op, arg = line[0], line[1:].rstrip("\r\n")
                if op == "+":
                    snp_id, chrom, pos = arg.split("\t")
                    yield snp_id, chrom, pos
                    continue
                count = int(arg)
                if count < 0:
                    raise WGSExtractError(f"Template delta {path} overruns its base.")
                if op == "=":
                    taken = 0
                    for row in itertools.islice(base, count):
                        taken += 1
                        yield row
                    if taken != count:
                        raise WGSExtractError(
                            f"Template delta {path} overruns its base."
                        )
                elif op == "-":
                    if sum(1 for _ in itertools.islice(base, count)) != count:
                        raise WGSExtractError(
                            f"Template delta {path} overruns its base."
                        )
                else:
                    raise WGSExtractError(f"Template delta {path}: bad line {line!r}")
        return
    raw_lines = _read_template_text(path).splitlines(keepends=True)
    header = (raw_lines[0] if raw_lines else "").rstrip("\r\n").split("\t")
    base_info = get_template_format(header[-1]) if len(header) == 2 else None
    if header[0] != "#base" or base_info is None or base_info["parts"] != 1:
        raise WGSExtractError(f"Template delta {path} names no shipped base.")
    base_path = _delta_base_path(path, header[1], base_info)
    if not base_path.exists():
        raise WGSExtractError(f"Template delta {path}: base {header[1]} missing.")
    base_rows = list(_body_rows(header[1], str(base_path), depth + 1, stream=False))
    base_len = len(base_rows)
    idx = 0
    for line in raw_lines[1:]:
        op, arg = line[0], line[1:].rstrip("\r\n")
        if op == "+":
            snp_id, chrom, pos = arg.split("\t")
            yield snp_id, chrom, pos
            continue
        count = int(arg)
        end = idx + count
        if count < 0 or end > base_len:
            raise WGSExtractError(f"Template delta {path} overruns its base.")
        if op == "=":
            yield from base_rows[idx:end]
            idx = end
        elif op == "-":
            idx = end
        else:
            raise WGSExtractError(f"Template delta {path}: bad line {line!r}")


@functools.lru_cache(maxsize=1)
def _cached_template_corrections(
    contents: bytes,
) -> Mapping[tuple[str, str, str], str]:
    corrections: dict[tuple[str, str, str], str] = {}
    with io.TextIOWrapper(io.BytesIO(contents), encoding="utf-8") as f:
        for line in f:
            if line.startswith("#") or not line.strip():
                continue
            template, snp_id, _chrom, pos, corrected = line.rstrip("\n").split("\t")
            corrections[(template, snp_id, pos)] = corrected
    return corrections


def _template_corrections() -> Mapping[tuple[str, str, str], str]:
    """{(template, ID, position): corrected position} from corrections.tsv."""
    # File metadata can stay unchanged on rewrite. Reuse parsing only for
    # identical bytes, and on a miss parse the same bytes we keyed on.
    return _cached_template_corrections(CORRECTIONS_TABLE.read_bytes())


def _position_sort_key(row: tuple[str, str, str]) -> tuple[int, int]:
    pos = row[2]
    return (0, int(pos)) if pos.isdigit() else (1, 0)


def _sort_within_chromosomes(
    rows: Iterable[tuple[str, str, str]],
) -> Iterator[tuple[str, str, str]]:
    """Yield rows in coordinate order within each chromosome block, preserving
    chromosome order and relative order of ties."""
    current_chrom: str | None = None
    bucket: list[tuple[str, str, str]] = []
    prev_key: tuple[int, int] | None = None
    unsorted = False
    for row in rows:
        chrom = row[1]
        key = _position_sort_key(row)
        if chrom != current_chrom:
            if bucket:
                if unsorted:
                    bucket.sort(key=_position_sort_key)
                yield from bucket
            current_chrom = chrom
            bucket = [row]
            prev_key = key
            unsorted = False
        else:
            if prev_key is not None and key < prev_key:
                unsorted = True
            prev_key = key
            bucket.append(row)
    if bucket:
        if unsorted:
            bucket.sort(key=_position_sort_key)
        yield from bucket


def template_rows(
    format_name: str, path: str, *, stream: bool | None = None
) -> Iterator[tuple[str, str, str]]:
    """(ID, chromosome, position) of each marker in a template body, as the
    vendor names them, with corrections.tsv's fixes applied."""
    corrections = {
        (snp_id, pos): corrected
        for (template, snp_id, pos), corrected in _template_corrections().items()
        if template == format_name
    }
    use_stream = _STREAM_TEMPLATE_BODIES.get() if stream is None else stream
    rows = _body_rows(format_name, path, stream=use_stream)
    if not corrections:
        return rows
    return (
        (snp_id, chrom, corrections.get((snp_id, pos), pos))
        for snp_id, chrom, pos in rows
    )


def lift_to_grch37(
    lifter: LiftOver, chrom: str, pos: str, build: str | None = None
) -> tuple[str, str, bool] | None:
    """An NCBI36 or GRCh38 template position on GRCh37 (vendor chromosome
    naming), and whether it lies in a region inverted between the builds; None
    unless the chain places it exactly once on a primary chromosome.

    A GRCh38 template's MT keeps its position: GRCh37's MT and GRCh38's chrM
    are both the rCRS; a chain is not used for it."""
    if not pos.isdigit():
        return None
    if build == "GRCh38" and _chrom_for_liftover(chrom) == "chrM":
        if not 1 <= int(pos) <= _RCRS_LENGTH:
            return None
        return _chrom_from_liftover("chrM"), pos, False
    hit = sole_placement(
        lifter.convert_coordinate(_chrom_for_liftover(chrom), int(pos) - 1)
    )
    if isinstance(hit, str) or "_" in hit.chrom:
        return None
    return _chrom_from_liftover(hit.chrom), str(hit.position + 1), hit.strand == "-"


def _valid_delta_chain(path: str) -> bool:
    """Whether a delta body's #base chain resolves to an installed base."""
    current = path
    for _ in range(_MAX_DELTA_DEPTH):
        if not _may_read_template_body(current):
            return False
        if not current.endswith(DELTA_SUFFIX):
            return Path(current).exists()
        try:
            with gzip.open(current, "rt", encoding="utf-8") as f:
                header = f.readline().rstrip("\n").split("\t")
        except OSError:
            return False
        info = get_template_format(header[-1]) if len(header) == 2 else None
        if header[0] != "#base" or info is None or info["parts"] != 1:
            return False
        current = str(_delta_base_path(current, header[1], info))
    return (
        not current.endswith(DELTA_SUFFIX)
        and _may_read_template_body(current)
        and Path(current).exists()
    )


def _select_template_root(
    roots: list[str], format_name: str, fmt_info: TemplateFormat
) -> tuple[str, list[str]] | None:
    """Pick the first root whose body files exist, have valid delta bases, and
    are not superseded by a newer packaged body in a later root."""
    fallback: tuple[str, list[str]] | None = None
    for root in roots:
        bodies = _template_body_paths(root, format_name, fmt_info)
        if not all(Path(p).exists() and _valid_delta_chain(p) for p in bodies):
            continue
        if any(is_superseded_classic_body(format_name, p) for p in bodies):
            fallback = fallback or (root, bodies)
            continue
        return root, bodies
    return fallback


def _resolve_templates_for_format(
    templates_dir: TemplateSearchInput, format_name: str, fmt_info: TemplateFormat
) -> tuple[str, list[str]]:
    roots = _resolve_templates_roots(templates_dir)
    if not roots:
        raise WGSExtractError(
            f"Microarray templates not found near {templates_dir!r}; "
            f"cannot generate {format_name} output."
        )
    selected = _select_template_root(roots, format_name, fmt_info)
    if selected is not None:
        return selected
    first_missing = next(
        (
            path
            for root in roots
            for path in _template_body_paths(root, format_name, fmt_info)
            if not Path(path).exists()
        ),
        _template_body_paths(roots[0], format_name, fmt_info)[0],
    )
    raise WGSExtractError(f"Template body not found: {first_missing}")


def template_resource_paths(
    templates_dir: TemplateSearchInput, format_name: str
) -> list[Path]:
    """The actual selected vendor header, bodies and packaged corrections."""
    if format_name == COMBINED_V3_FORMAT:
        paths: list[Path] = []
        seen: set[Path] = set()
        for name in COMBINED_V3_TEMPLATES:
            for path in template_resource_paths(templates_dir, name):
                if path not in seen:
                    seen.add(path)
                    paths.append(path)
        return paths
    fmt = get_template_format(format_name)
    if fmt is None:
        return []
    try:
        root, bodies = _resolve_templates_for_format(templates_dir, format_name, fmt)
    except WGSExtractError:
        # Freshness checks must not discard a CombinedKit when conversion fails.
        return []
    return [
        Path(root, "head", format_name + fmt["suffix"]),
        *(Path(body) for body in bodies),
        *(base for body in bodies for base in delta_bases(body)),
        CORRECTIONS_TABLE,
    ]


def liftover_hg38_to_hg19(
    input_txt: str,
    output_txt: str,
    chain_file: str,
    templates_dir: TemplateSearchInput = None,
    *,
    reflib_dir: str | None = None,
) -> LiftoverCounts:
    """
    Performs liftover from hg38 to hg19 using pyliftover; returns the sites'
    outcomes. Unmapped, alternate-contig, multiply-placed and colliding sites are
    left out, so vendor files report them as no-calls.
    MT stays in rCRS coordinates, matching hg38 and GRCh37 chip templates.
    Ported from WGS Extract v4 program/hg38tohg19.py.
    """
    if not Path(chain_file).exists():
        raise FileNotFoundError(f"Liftover chain file not found: {chain_file}")

    headers: list[str] = []
    records: list[tuple[str, str]] = []
    coordinates: list[tuple[str, int]] = []

    with open(input_txt, encoding="utf-8") as f_source:
        for line in f_source:
            if line.startswith("#"):
                headers.append(line)
                continue

            parts = line.strip().split("\t")
            if len(parts) < 4:
                continue

            snp_id, chrom, pos, result = parts[0], parts[1], parts[2], parts[3]

            try:
                position = int(pos)
            except (ValueError, TypeError):
                continue
            records.append((snp_id, result))
            coordinates.append((_chrom_for_liftover(chrom), position))

    projections, counts = project_coordinates(
        coordinates, chain_file, reflib_dir, preserve_rcrs=True
    )
    if counts.lifted < len(coordinates):
        logging.warning(
            f"Liftover left out {len(coordinates) - counts.lifted:,} sites: "
            f"{counts.unmapped:,} not in hg19, {counts.alt_contig:,} on an alternate "
            f"contig, {counts.ambiguous:,} placed more than once, "
            f"{counts.collision:,} sharing an hg19 position with another site."
        )

    with open(output_txt, "w", encoding="utf-8", newline="\n") as f:
        # 1. Use preserved headers from source if any
        if headers:
            f.writelines(headers)
        # 2. Fallback: If no headers and templates_dir provided, try finding 23andMe_V3 head
        elif templates_dir:
            for templates_root in _resolve_templates_roots(templates_dir):
                head_path = str(Path(templates_root, "head", "23andMe_V3.txt"))
                if Path(head_path).exists():
                    with open(head_path, encoding="utf-8") as f_h:
                        f.writelines(f_h.readlines())
                    break

        for projection in projections:
            snp_id, result = records[projection.source_index]
            if projection.inverted:
                result = sort_alleles(result.translate(_COMPLEMENT))
            out_chrom = _chrom_from_liftover(projection.chrom)
            f.write(f"{snp_id}\t{out_chrom}\t{projection.position}\t{result}\n")
    return counts


@dataclass(frozen=True)
class VendorOutputProfile:
    layout: str = "tsv"
    haploid_style: str = "doubled"
    allele_order: str = "sorted"
    no_call: str = "--"
    indel_encoding: str = "unknown"
    normalize_mt: bool = False
    # A man's X is one letter in the PARs too (male kits' X has no hets there).
    haploid_x_pars: bool = False


@functools.cache
def vendor_output_profile(format_name: str) -> VendorOutputProfile:
    if "Ancestry" in format_name:
        return VendorOutputProfile(
            layout="split_alleles", no_call="00", indel_encoding="ID"
        )
    if "23andMe" in format_name:
        return VendorOutputProfile(
            haploid_style="single" if format_name.startswith("23andMe") else "doubled",
            indel_encoding="ID",
            normalize_mt=True,
        )
    if format_name.startswith("MyHeritage_"):
        return VendorOutputProfile(
            layout="quoted_csv",
            allele_order="legacy_myheritage_v1"
            if format_name == "MyHeritage_V1"
            else "sorted",
            indel_encoding="ID",
        )
    if format_name == "FTDNA_V2":
        return VendorOutputProfile(layout="quoted_csv")
    if format_name.startswith(("FTDNA_", "meuDNA_")):
        return VendorOutputProfile(layout="csv")
    if format_name == "Genera_V1":
        # Genera writes MT and Y calls as one letter, but X as two.
        return VendorOutputProfile(layout="csv", haploid_style="single_ymt")
    if format_name == "SelfDecode_V1":
        return VendorOutputProfile(haploid_style="single", haploid_x_pars=True)
    return VendorOutputProfile()


def write_formatted_line(
    f: TextIO,
    format_name: str,
    snp_id: str,
    chrom: str,
    pos: str,
    result: str,
    eol: str = "\n",
) -> None:
    """Writes a line in the specific vendor format. Ported from WGS Extract v4
    program/aconv.py."""

    profile = vendor_output_profile(format_name)
    if profile.layout == "split_alleles":
        if result == "--":
            result = profile.no_call
        # Ancestry expects tab separated alleles
        if len(result) == 2:
            val = f"{result[0]}\t{result[1]}"
        else:
            val = "0\t0"  # Fallback
        f.write(f"{snp_id}\t{chrom}\t{pos}\t{val}{eol}")

    elif profile.normalize_mt:
        if chrom == "M":
            chrom = "MT"
        f.write(f"{snp_id}\t{chrom}\t{pos}\t{result}{eol}")

    elif profile.layout == "quoted_csv":
        if profile.allele_order == "legacy_myheritage_v1":
            if result == "CT":
                result = "TC"
            elif result == "GT":
                result = "TG"
        f.write(f'"{snp_id}","{chrom}","{pos}","{result}"{eol}')

    elif profile.layout == "csv":
        f.write(f"{snp_id},{chrom},{pos},{result}{eol}")

    else:
        # Generic fallback
        f.write(f"{snp_id}\t{chrom}\t{pos}\t{result}{eol}")


def _in_x_par(pos: str, build: str | None = "GRCh37") -> bool:
    return pos.isdigit() and is_par_x(int(pos), build) is True


@dataclass
class GenotypeTally:
    """Called, heterozygous and no-call ("--") genotype counts."""

    sites: int = 0
    called: int = 0
    het: int = 0

    def add(self, genotype: str) -> None:
        self.sites += 1
        if genotype and genotype != "--":
            self.called += 1
            self.het += genotype[0] != genotype[-1]

    @property
    def no_call_rate(self) -> float:
        return 1 - self.called / self.sites if self.sites else 0.0

    @property
    def homozygosity(self) -> float:
        return 1 - self.het / self.called if self.called else 0.0


def tally_genotypes(genotypes: Iterable[str]) -> GenotypeTally:
    tally = GenotypeTally()
    for genotype in genotypes:
        tally.add(genotype)
    return tally


def is_autosome(chrom: str) -> bool:
    key = strip_chr_prefix(chrom)
    return key.isdigit() and 1 <= int(key) <= 22


_HEAD_FIELDS = ("{snps}", "{sex}", "{date}")
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

PROVENANCE_PREFIX = "# Generated by WGS Extract "

_PROTECTED_HEADER_TOKENS = (
    "build",
    "grch",
    "hg18",
    "hg19",
    "hg38",
    "chm13",
    "t2t",
    "strand",
    "assembly:",
    "source:",
    "chromosomes:",
    "snps:",
    "sex:",
    "date created:",
    "pipeline version:",
    "rsid",
)


def format_provenance_line(
    source_name: str,
    *,
    read_depth: float | None = None,
    tool: str = "WGS Extract",
    version: str | None = None,
) -> str:
    """Format a single-line ``# ...`` provenance comment for generated microarray files."""
    from wgsextract_cli import __version__

    ver = version if version is not None else __version__
    depth_part = (
        f" (mean read depth {read_depth:.1f}x)"
        if read_depth is not None and read_depth > 0
        else ""
    )
    return f"# Generated by {tool} v{ver} from {source_name}{depth_part}"


def _is_protected_header_line(line: str) -> bool:
    stripped = line.lstrip()
    if stripped.startswith("##"):
        return True
    lowered = stripped.lower()
    return any(token in lowered for token in _PROTECTED_HEADER_TOKENS)


def apply_provenance_to_header(head: str, provenance_line: str | None) -> str:
    """Replace one non-essential comment line near the end of *head* with *provenance_line*.

    Preserves the exact line count, line endings, the first two lines, and the
    final column header line. Headers without a replaceable comment line (such
    as FTDNA, Genera, MTHFR, TellMeGen, meuDNA, 23andMe_V4, or short
    metadata-only headers) are returned unchanged.
    """
    if not head or not provenance_line:
        return head
    prov = provenance_line.strip()
    if not prov:
        return head
    if not prov.startswith("#"):
        prov = "# " + prov
    eol = "\r\n" if "\r\n" in head else "\n"
    had_trailing_eol = head.endswith(("\r\n", "\n"))
    lines = head.splitlines()
    if len(lines) < 4:
        return head
    # Never touch lines 0-1 (first two lines) or the last line (column header).
    candidates = [
        i for i in range(2, len(lines) - 1) if lines[i].lstrip().startswith("#")
    ]
    if not candidates:
        return head
    target_idx: int | None = None
    # Prefer the last blank '#' comment line near the end.
    for i in reversed(candidates):
        if lines[i].strip() == "#":
            target_idx = i
            break
    # Otherwise pick the last non-metadata comment line.
    if target_idx is None:
        for i in reversed(candidates):
            if not _is_protected_header_line(lines[i]):
                target_idx = i
                break
    if target_idx is None:
        return head
    lines[target_idx] = prov
    result = eol.join(lines)
    if had_trailing_eol:
        result += eol
    return result


def extract_provenance_line(path: str | Path) -> str | None:
    """Return the first WGS Extract provenance comment from *path*, if present."""
    try:
        with open(path, encoding="utf-8") as fh:
            for _ in range(30):
                line = fh.readline()
                if not line or not line.startswith("#"):
                    break
                if line.startswith(PROVENANCE_PREFIX):
                    return line.strip()
    except OSError:
        return None
    return None


def _fill_head(head: str, rows: int, male: bool, today: date | None = None) -> str:
    """A head template with the kit's marker count, sex and date filled in, as
    SelfDecode writes them ("SNPs: 686779", "Sex: M", "July 14, 2023")."""
    day = today or date.today()
    return (
        head.replace("{snps}", str(rows))
        .replace("{sex}", "M" if male else "F")
        .replace("{date}", f"{_MONTHS[day.month - 1]} {day.day}, {day.year}")
    )


def _kit_is_male(
    calls: dict[tuple[str, str], str], build: str | None = "GRCh37"
) -> bool:
    """Whether the kit's chrX outside the PARs is (nearly) all homozygous, as a
    man's haploid X is; a woman's has thousands of heterozygous chip markers."""
    x = tally_genotypes(
        genotype
        for (chrom, pos), genotype in calls.items()
        if chrom == "X" and not _in_x_par(pos, build)
    )
    return x.called >= 100 and x.het < 0.05 * x.called


def _haploid_letter(
    genotype: str,
    chrom: str,
    pos: str,
    male: bool,
    x_pars: bool = False,
    *,
    build: str | None = "GRCh37",
) -> str:
    """23andMe writes a haploid call as one letter: MT, Y, and a man's X
    outside the PARs (male is False for vendors writing X with two); x_pars
    for vendors writing his whole X so, as SelfDecode does."""
    haploid = chrom in ("MT", "M", "Y") or (
        chrom == "X" and male and (x_pars or not _in_x_par(pos, build))
    )
    if haploid and len(genotype) == 2 and genotype[0] == genotype[1] != "-":
        return genotype[0]
    return genotype


def convert_to_vendor_format(
    format_name: str,
    combined_kit_txt: str,
    output_path: str,
    templates_dir: TemplateSearchInput,
    lift_chain: str | None = None,
    *,
    identity: MicroarrayIdentity | None = None,
    indel_calls: Mapping[tuple[str, str, str], str] | None = None,
    quirks: str = "corrected",
    source_build: str | None = None,
    provenance_line: str | None = None,
) -> GenotypeTally:
    """
    Converts a CombinedKit.txt (GRCh37) to a vendor-specific format using
    templates. Ported from WGS Extract v4 program/aconv.py. Returns the tally of the
    autosomal genotypes written.

    A template on another build (FTDNA's NCBI36 Affymetrix export, its GRCh38
    Y files) finds its calls at its markers' GRCh37 positions, lifted with
    lift_chain (the bootstrap's NCBI36_to_GRCh37 or GRCh38_to_GRCh37); without
    the chain, by marker ID.

    Calls are written on the forward strand (quirks="corrected"); "vendor"
    writes the markers the vendor reported on the reverse strand that way.
    """
    from wgsextract_cli.core.microarray.quirks import vendor_strand_flips

    flips = vendor_strand_flips(format_name) if quirks == "vendor" else frozenset()
    flipped = 0
    fmt_info = get_template_format(format_name)
    if not fmt_info:
        raise WGSExtractError(f"Unknown microarray format: {format_name}")

    build = fmt_info.get("build")
    same_non_grch37_build = bool(
        build and source_build and build.strip().lower() == source_build.strip().lower()
    )
    match_rsid = bool(build) and not lift_chain and not same_non_grch37_build
    lifter = (
        LiftOver(lift_chain)
        if build and lift_chain and not same_non_grch37_build
        else None
    )
    if match_rsid:
        logging.warning(
            f"No chain to place {format_name}'s {build} markers on GRCh37; "
            "matching its markers by ID instead."
        )
    called_variants: dict[tuple[str, str], str] = {}
    called_by_rsid: dict[str, str] = {}
    # The kit's X calls tell its sex, whichever way markers are matched.
    x_calls: dict[tuple[str, str], str] = {}
    check_rsids = bool(identity and identity.resolve_rsids)
    identity_counts: Counter[str] = Counter()
    with open(combined_kit_txt, encoding="utf-8") as f:
        for line in f:
            if line.startswith("#"):
                if provenance_line is None and line.startswith(PROVENANCE_PREFIX):
                    provenance_line = line.strip()
                continue
            parts = line.strip().split("\t")
            if len(parts) >= 4:
                canonical_id = parts[0]
                if check_rsids:
                    source_identity = resolve_rsid(canonical_id)
                    if source_identity.current is None:
                        identity_counts[
                            "excluded_source_" + source_identity.status
                        ] += 1
                        continue
                    canonical_id = source_identity.current
                if parts[1] == "X":
                    x_calls[parts[1], parts[2]] = parts[3]
                if match_rsid:
                    previous = called_by_rsid.get(canonical_id)
                    if check_rsids and previous is not None and previous != parts[3]:
                        called_by_rsid[canonical_id] = "--"
                        identity_counts["conflicting_source_rows"] += 1
                    else:
                        called_by_rsid[canonical_id] = parts[3]
                else:
                    source_key = (str(parts[1]), str(parts[2]))
                    previous = called_variants.get(source_key)
                    if check_rsids and previous is not None and previous != parts[3]:
                        called_variants[source_key] = "--"
                        identity_counts["conflicting_source_rows"] += 1
                    else:
                        called_variants[source_key] = parts[3]
    profile = vendor_output_profile(format_name)
    haploid_style = profile.haploid_style
    single_letter_haploid = haploid_style != "doubled"

    templates_root, body_templates = _resolve_templates_for_format(
        templates_dir, format_name, fmt_info
    )

    head_template = Path(templates_root, "head", f"{format_name}{fmt_info['suffix']}")
    head = head_template.read_bytes().decode() if head_template.exists() else ""
    if provenance_line:
        head = apply_provenance_to_header(head, provenance_line)
    # The body's line endings follow the head's (CRLF for 23andMe and AncestryDNA).
    eol = "\r\n" if head.endswith("\r\n") else "\n"
    # A head naming the kit's marker count, sex or date is written after the body.
    head_fields = any(field in head for field in _HEAD_FIELDS)
    # A man's X counts as haploid only for the vendors writing it as one letter.
    male = (haploid_style == "single" or head_fields) and _kit_is_male(
        x_calls, build=source_build or "GRCh37"
    )
    template_build = build or "GRCh37"
    # Write to a temp name so a failure never leaves a truncated vendor file.
    tmp_path = output_path + ".tmp"
    body_path = tmp_path + ".body" if head_fields else tmp_path
    rows = 0
    autosomal = GenotypeTally()
    try:
        with open(body_path, "w", encoding="utf-8", newline="") as f_out:
            if not head_fields:
                f_out.write(head)
            for body_template in body_templates:
                for t_id, t_chrom, t_pos in _sort_within_chromosomes(
                    template_rows(format_name, body_template)
                ):
                    target_id = t_id
                    excluded = False
                    if check_rsids:
                        target_identity = resolve_rsid(t_id)
                        excluded = target_identity.current is None
                        target_id = target_identity.current or t_id
                        if target_identity.status != "unlisted":
                            identity_counts["template_" + target_identity.status] += 1
                    if excluded:
                        result = "--"
                    elif match_rsid:
                        result = called_by_rsid.get(target_id, "--")
                    else:
                        key: tuple[str, str] | None = (vendor_chrom(t_chrom), t_pos)
                        inverted = False
                        if lifter:
                            lifted = lift_to_grch37(lifter, t_chrom, t_pos, build)
                            key = lifted[:2] if lifted else None
                            inverted = bool(lifted and lifted[2])
                        result = called_variants.get(key, "--") if key else "--"
                        if inverted and result != "--":
                            # GRCh37's forward strand is the template build's reverse here.
                            result = sort_alleles(result.translate(_COMPLEMENT))
                        if result != "--" and key and (t_id, *key) in flips:
                            result = sort_alleles(result.translate(_COMPLEMENT))
                            flipped += 1
                    if not excluded and indel_calls is not None:
                        result = indel_calls.get((t_id, t_chrom, t_pos), result)
                    if is_autosome(vendor_chrom(t_chrom)):
                        autosomal.add(result)
                    if single_letter_haploid:
                        result = _haploid_letter(
                            result,
                            vendor_chrom(t_chrom),
                            t_pos,
                            male,
                            profile.haploid_x_pars,
                            build=template_build,
                        )
                    write_formatted_line(
                        f_out, format_name, t_id, t_chrom, t_pos, result, eol
                    )
                    rows += 1
        if head_fields:
            with open(tmp_path, "wb") as f_out, open(body_path, "rb") as f_body:
                f_out.write(_fill_head(head, rows, male).encode())
                shutil.copyfileobj(f_body, f_out)
        Path(tmp_path).replace(output_path)
        if quirks == "vendor":
            logging.info(
                f"{format_name}: {flipped} calls written on the reverse strand, "
                f"as the vendor reported {len(flips)} known markers."
            )
        if check_rsids:
            logging.warning(
                f"{format_name}: rsID identity checks {dict(identity_counts)}. "
                "Retired, ambiguous, unresolved and conflicting records remain no-calls; "
                "rsID resolution does not infer a probe strand."
            )
    finally:
        for path in {tmp_path, body_path}:
            Path(path).unlink(missing_ok=True)
    return autosomal
