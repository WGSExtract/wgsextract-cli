"""Install and open the pinned GRCh38 GTEx v10 eQTL tracks."""

__lazy_modules__ = ["sqlite3"]

import json
import logging
import math
import re
import shlex
import sqlite3
import tarfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path, PurePath, PureWindowsPath
from tempfile import TemporaryDirectory

from wgsextract_cli.core import gtex_pairs, read_scope
from wgsextract_cli.core._gtex_track import (
    _DATABASE as _DATABASE,
)
from wgsextract_cli.core._gtex_track import (
    _SCHEMA as _SCHEMA,
)
from wgsextract_cli.core._gtex_track import (
    BUILD as BUILD,
)
from wgsextract_cli.core._gtex_track import (
    LABEL as LABEL,
)
from wgsextract_cli.core._gtex_track import (
    GtexPathError as GtexPathError,
)
from wgsextract_cli.core._gtex_track import (
    _allowed as _allowed,
)
from wgsextract_cli.core._gtex_track import (
    _database as _database,
)
from wgsextract_cli.core._gtex_track import (
    _generation as _generation,
)
from wgsextract_cli.core._gtex_track import (
    _sha256 as _sha256,
)
from wgsextract_cli.core._gtex_track import (
    _source as _source,
)
from wgsextract_cli.core._gtex_track import (
    _track_paths,
)
from wgsextract_cli.core._gtex_track import (
    install_flags as install_flags,
)
from wgsextract_cli.core._gtex_track import (
    installed as installed,
)
from wgsextract_cli.core._gtex_track import (
    label as label,
)
from wgsextract_cli.core._gtex_track import (
    missing as missing,
)
from wgsextract_cli.core._gtex_track import (
    open_track as open_track,
)
from wgsextract_cli.core._gtex_track import (
    path as path,
)
from wgsextract_cli.core._gtex_track import (
    receipt_path as receipt_path,
)
from wgsextract_cli.core._gtex_track import (
    require_allowed as require_allowed,
)
from wgsextract_cli.core._gtex_track import (
    resource as resource,
)
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.chromosomes import has_chr_prefix
from wgsextract_cli.core.download_progress import CancelEvent
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.table_writer import require_pyarrow
from wgsextract_cli.core.utils import WGSExtractError

_TISSUE = re.compile(r"([A-Za-z0-9_-]+)\.v10\.eQTLs\.SuSiE_summary\.parquet")
_COLUMNS = ["variant_id", "phenotype_id", "gene_name", "pip", "afc", "cs_id"]
SEQUENCE = re.compile(r"[ACGTN]+", re.IGNORECASE | re.ASCII)


def _paths(table: PurePath, *, download: bool = False) -> tuple[Path, ...]:
    from wgsextract_cli.core.ref_library.download_resume import partial_paths

    return (
        *_track_paths(table),
        *(partial_paths(table) if download else ()),
    )


def guarded_paths(
    ref: Path | None, pairs: str | None = None, *, download: bool = False
) -> Iterator[tuple[str, Path]]:
    from wgsextract_cli.core.ref_library.resolver import library_roots

    if ref is not None:
        # Authorize the configured FASTA before resolving its library.
        yield "ref", ref
        windows = PureWindowsPath(ref)
        if not ref.is_absolute() and windows.drive:
            yield from (
                ("ref", p)
                for p in _paths(
                    windows / "downloads" / _database(pairs), download=download
                )
            )
            return
    yield from (
        ("ref", p)
        for p in _paths(path(library_roots(ref).root, pairs), download=download)
    )


def parse_variant(variant: str) -> tuple[str, int, str, str]:
    chrom, pos_text, ref, alt, build = variant.rsplit("_", 4)
    pos = int(pos_text)
    if not (
        build == "b38"
        and has_chr_prefix(chrom)
        and pos > 0
        and SEQUENCE.fullmatch(ref)
        and SEQUENCE.fullmatch(alt)
    ):
        raise ValueError(f"invalid GRCh38 GTEx variant ID {variant!r}")
    return chrom, pos, ref.upper(), alt.upper()


def _association(
    variant: str,
    gene: str,
    gene_name: str | None,
    pip: float,
    afc: float | None,
    cs: int,
    tissue: str,
    ordinal: int,
) -> tuple[str, int, str, str, int, str, str, str | None, int, float, float | None]:
    if not (gene and 0 <= pip <= 1 and cs > 0):
        raise ValueError(f"invalid SuSiE association for {variant}, {gene}, {tissue}")
    return (
        *parse_variant(variant), ordinal, tissue, gene, gene_name, cs, pip,
        afc if afc is not None and math.isfinite(afc) else None,
    )  # fmt: skip


def _load(archive: Path, db: sqlite3.Connection, cancel: CancelEvent | None) -> None:
    from pyarrow.parquet import ParquetFile

    db.executescript(
        """
        CREATE TABLE association (
            chrom TEXT, pos INTEGER, ref TEXT, alt TEXT, ordinal INTEGER,
            tissue TEXT, gene TEXT, gene_name TEXT, cs INTEGER, pip REAL, afc REAL,
            PRIMARY KEY (chrom, pos, ref, alt, ordinal)
        ) WITHOUT ROWID;
        """
    )
    db.execute(f"PRAGMA user_version={_SCHEMA}")
    db.execute("PRAGMA cache_size=-131072")
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    ordinal = 0
    seen: set[str] = set()
    with tarfile.open(archive, "r:") as bundle:
        for member in bundle:
            name = _TISSUE.fullmatch(member.name)
            if not member.isfile() or not name or name[1] in seen:
                raise ValueError(f"unexpected archive member {member.name!r}")
            tissue = name[1]
            seen.add(tissue)
            stream = bundle.extractfile(member)
            assert stream is not None
            with stream, ParquetFile(stream) as parquet:
                for batch in parquet.iter_batches(columns=_COLUMNS, use_threads=False):
                    if cancel and cancel.is_set():
                        raise WGSExtractError("Cancelled.")
                    variants, genes, symbols, pips, afcs, sets = [
                        column.to_pylist() for column in batch.columns
                    ]
                    rows = [
                        _association(
                            variant,
                            gene,
                            symbol,
                            pip,
                            afc,
                            cs,
                            tissue,
                            ordinal + offset,
                        )
                        for offset, (variant, gene, symbol, pip, afc, cs) in enumerate(
                            zip(variants, genes, symbols, pips, afcs, sets, strict=True)
                        )
                    ]
                    db.executemany(
                        "INSERT INTO association VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows
                    )
                    ordinal += len(rows)
    if not ordinal:
        raise ValueError("the archive contains no SuSiE associations")
    db.commit()


def install(
    table: Path, *, pairs: str | None = None, cancel: CancelEvent | None = None
) -> None:
    if not all(read_scope.may_follow(item) for item in _paths(table, download=True)):
        raise WGSExtractError(
            f"GTEx track is outside allowed reference folders: {table}"
        )
    require_pyarrow(shlex.join(["data", "get", "gtex", *install_flags(pairs)]))
    from pyarrow import ArrowException

    source = _source(pairs)
    table.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".gtex-v10-", dir=table.parent) as stage:
        archive = Path(stage, "gtex-v10.tar")
        logging.info(
            "Downloading public %s data from %s (%s).",
            label(pairs),
            source["source_url"],
            "174 MB"
            if pairs is None
            else "2.56 GB upstream archive; one tissue installed",
        )
        if not download_file(
            source["source_url"],
            str(archive),
            cancel_event=cancel,
            expected_sha256=source["source_sha256"],
            resolve_release_digest=False,
            use_mirrors=False,
            manifest_for=archive,
            stage_for=table,
        ):
            raise WGSExtractError(
                f"Could not download and verify {label(pairs)} (SHA-256)."
            )
        logging.info("Indexing the GTEx tissue summaries for offline lookup.")
        staged = Path(stage, table.name)
        receipt = receipt_path(staged)
        try:
            with closing(sqlite3.connect(staged)) as db:
                if pairs is None:
                    _load(archive, db, cancel)
                else:
                    gtex_pairs.load(archive, db, pairs, _SCHEMA, cancel, parse_variant)
            document = {**source, "database_sha256": _sha256(staged, cancel)}
            receipt.write_text(
                json.dumps(document, indent=2) + "\n", encoding="utf-8", newline="\n"
            )
        except (
            ArrowException,
            EOFError,
            tarfile.TarError,
            sqlite3.Error,
            OSError,
            TypeError,
            ValueError,
        ) as exc:
            raise WGSExtractError(f"Could not prepare {label(pairs)}: {exc}") from exc
        publish_output_set({receipt: receipt_path(table), staged: table})
