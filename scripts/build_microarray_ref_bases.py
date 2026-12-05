#!/usr/bin/env python3
"""Build packaged microarray reference-base tables (GRCh37 and GRCh38).

Collects every unique (chrom, pos) across all packaged and reference-library
microarray template bodies (applying corrections.tsv and lifting cross-build
templates via UCSC chains), extracts the uppercase forward-strand reference
base (A/C/G/T) from indexed GRCh37 (rCRS MT) and GRCh38 (rCRS chrM) FASTAs,
and writes deterministic compact binary tables to
``src/wgsextract_cli/assets/microarray/ref_bases/``.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from pyliftover import LiftOver

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from wgsextract_cli.core.microarray.coordinates import sole_placement  # noqa: E402
from wgsextract_cli.core.microarray.ref_bases import (  # noqa: E402
    ASSETS_DIR,
    PRIMARY_CHROMS,
    _parse_fai_contigs,
    decode_ref_bases,
    write_ref_bases,
)
from wgsextract_cli.core.microarray.templates import (  # noqa: E402
    _PACKAGED_TEMPLATES,
    _body_rows,
    _chrom_for_liftover,
    _chrom_from_liftover,
    _resolve_templates_roots,
    get_template_format,
    lift_to_grch37,
    template_rows,
    vendor_chrom,
)

_PRIMARY_SET = frozenset(PRIMARY_CHROMS)
_VALID_BASES = frozenset("ACGT")
_RCRS_LENGTH = 16569


def _template_format_from_filename(path: Path) -> str:
    name = path.name
    for suffix in (".delta.gz", ".gz", ".txt", ".csv"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    # Strip split part suffixes like _1 .. _5 when the stem matches a known format.
    if "_" in name and name.rsplit("_", 1)[1].isdigit():
        stem = name.rsplit("_", 1)[0]
        if get_template_format(stem) is not None:
            return stem
    return name


def _collect_template_sites(
    roots: list[str],
    hg18_to_hg19: Path | None,
    hg38_to_hg19: Path | None,
    hg19_to_hg38: Path | None,
) -> tuple[dict[str, set[int]], dict[str, set[int]], list[str]]:
    grch37: dict[str, set[int]] = defaultdict(set)
    grch38: dict[str, set[int]] = defaultdict(set)
    lifter_18_19 = LiftOver(str(hg18_to_hg19)) if hg18_to_hg19 else None
    lifter_38_19 = LiftOver(str(hg38_to_hg19)) if hg38_to_hg19 else None
    lifter_19_38 = LiftOver(str(hg19_to_hg38)) if hg19_to_hg38 else None

    seen_files: set[str] = set()
    used_templates: list[str] = []

    for root in roots:
        body_dir = Path(root) / "body"
        if not body_dir.is_dir():
            continue
        for body_path in sorted(body_dir.iterdir()):
            if not body_path.is_file() or body_path.name.startswith("."):
                continue
            key = body_path.name
            if key in seen_files:
                continue
            seen_files.add(key)
            fmt_name = _template_format_from_filename(body_path)
            fmt = get_template_format(fmt_name)
            build = fmt.get("build") if fmt else None
            used_templates.append(f"{body_path.name} ({build or 'GRCh37'})")
            rows: list[tuple[str, str, str]] | None = None
            if fmt is not None:
                try:
                    rows_iter = template_rows(fmt_name, str(body_path))
                    rows = list(rows_iter)
                except Exception:
                    rows = None
            if rows is None:
                if body_path.name.endswith(".delta.gz"):
                    rows = []
                    with gzip.open(body_path, "rt", encoding="utf-8") as handle:
                        for line in handle:
                            if line.startswith("+"):
                                parts = line[1:].rstrip("\n").split("\t")
                                if len(parts) >= 3:
                                    rows.append((parts[0], parts[1], parts[2]))
                else:
                    rows = list(_body_rows(fmt_name, str(body_path)))
            for _rsid, raw_chrom, raw_pos in rows:
                if not raw_pos.isdigit():
                    continue
                pos = int(raw_pos)
                if pos < 1:
                    continue
                chrom = vendor_chrom(raw_chrom.strip().upper().removeprefix("CHR"))
                if chrom == "M":
                    chrom = "MT"
                if build == "GRCh38":
                    if chrom in _PRIMARY_SET:
                        grch38[chrom].add(pos)
                    if lifter_38_19 is not None:
                        lifted = lift_to_grch37(lifter_38_19, chrom, str(pos), "GRCh38")
                        if lifted is not None:
                            l_chrom, l_pos, _ = lifted
                            if l_chrom in _PRIMARY_SET and l_pos.isdigit():
                                grch37[l_chrom].add(int(l_pos))
                elif build == "NCBI36":
                    if lifter_18_19 is not None:
                        lifted = lift_to_grch37(lifter_18_19, chrom, str(pos))
                        if lifted is not None:
                            l_chrom, l_pos, _ = lifted
                            if l_chrom in _PRIMARY_SET and l_pos.isdigit():
                                grch37[l_chrom].add(int(l_pos))
                else:
                    if chrom in _PRIMARY_SET:
                        grch37[chrom].add(pos)

    # Also lift GRCh37 sites into GRCh38 so GRCh38 consumer exports have coverage.
    if lifter_19_38 is not None:
        for chrom, positions in grch37.items():
            if chrom == "MT":
                grch38["MT"].update(positions)
                continue
            lo_chrom = _chrom_for_liftover(chrom)
            for pos in positions:
                placement = sole_placement(
                    lifter_19_38.convert_coordinate(lo_chrom, pos - 1)
                )
                if isinstance(placement, str):
                    continue
                t_chrom = _chrom_from_liftover(placement.chrom)
                t_pos = int(placement.position) + 1
                if t_chrom in _PRIMARY_SET and t_pos >= 1:
                    grch38[t_chrom].add(t_pos)

    return grch37, grch38, used_templates


def _extract_bases(
    fasta_path: Path, sites_by_chrom: dict[str, set[int]], *, require_rcrs: bool = True
) -> dict[str, dict[int, str]]:
    fai_path = Path(f"{fasta_path}.fai")
    if not fai_path.is_file():
        raise FileNotFoundError(f"Missing FASTA index: {fai_path}")
    contigs = _parse_fai_contigs(fai_path)
    if require_rcrs and contigs.get("MT", ("", 0))[1] != _RCRS_LENGTH:
        raise ValueError(
            f"{fasta_path.name} MT contig length is {contigs.get('MT')}, "
            f"expected rCRS ({_RCRS_LENGTH} bp)."
        )
    extracted: dict[str, dict[int, str]] = {}
    for chrom in PRIMARY_CHROMS:
        positions = sites_by_chrom.get(chrom)
        if not positions or chrom not in contigs:
            continue
        fasta_contig, contig_len = contigs[chrom]
        proc = subprocess.run(
            ["samtools", "faidx", str(fasta_path), fasta_contig],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        seq = "".join(
            line.strip()
            for line in proc.stdout.splitlines()
            if line and not line.startswith(">")
        ).upper()
        if len(seq) != contig_len:
            raise ValueError(
                f"{fasta_path.name} {fasta_contig}: read {len(seq)} bp != {contig_len}"
            )
        chrom_bases: dict[int, str] = {}
        for pos in sorted(positions):
            if 1 <= pos <= contig_len:
                base = seq[pos - 1]
                if base in _VALID_BASES:
                    chrom_bases[pos] = base
        extracted[chrom] = chrom_bases
    return extracted


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--templates",
        action="append",
        default=[],
        help="Additional raw_file_templates root(s) (e.g. reference library).",
    )
    parser.add_argument("--grch37-fasta", type=Path, required=True)
    parser.add_argument("--grch38-fasta", type=Path, required=True)
    parser.add_argument("--hg18-to-hg19", type=Path)
    parser.add_argument("--hg38-to-hg19", type=Path)
    parser.add_argument("--hg19-to-hg38", type=Path)
    parser.add_argument("--output-dir", type=Path, default=ASSETS_DIR)
    args = parser.parse_args(argv)

    roots = _resolve_templates_roots([*args.templates, str(_PACKAGED_TEMPLATES)])
    print(f"Scanning template roots: {roots}")
    grch37_sites, grch38_sites, used_templates = _collect_template_sites(
        roots, args.hg18_to_hg19, args.hg38_to_hg19, args.hg19_to_hg38
    )
    print(f"Collected {len(used_templates)} template bodies.")
    print(
        f"Unique candidate sites: GRCh37={sum(len(s) for s in grch37_sites.values()):,}, "
        f"GRCh38={sum(len(s) for s in grch38_sites.values()):,}"
    )

    for build, fasta, sites, filename in (
        ("hg19", args.grch37_fasta, grch37_sites, "grch37.bin.gz"),
        ("hg38", args.grch38_fasta, grch38_sites, "grch38.bin.gz"),
    ):
        bases = _extract_bases(fasta, sites)
        out_path = args.output_dir / filename
        count = write_ref_bases(out_path, bases)
        size = out_path.stat().st_size
        digest = _sha256(out_path)
        with gzip.open(out_path, "rb") as gz:
            raw_bytes = gz.read()
        raw_size = len(raw_bytes)
        # Always verify round-trip decoding against the written file.
        table = decode_ref_bases(raw_bytes, build)
        if table.site_count != count:
            raise RuntimeError(
                f"Round-trip mismatch for {filename}: {table.site_count} != {count}"
            )
        print(
            f"Wrote {out_path}: {count:,} sites, {size:,} bytes gz ({raw_size:,} raw), "
            f"sha256={digest}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
