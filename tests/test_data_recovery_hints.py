"""Missing VEP and gnomAD-SV data hints must parse as current data commands."""

import hashlib
import json
import logging
import re
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.cli_helpers import parse_wgsextract
from wgsextract_cli import api
from wgsextract_cli.api import AnnotateGnomadSvParams
from wgsextract_cli.api.data import DataCheckParams, DataGetParams
from wgsextract_cli.commands.annotate import sv_frequency
from wgsextract_cli.commands.annotate.annotation_helpers import require_annotation_file
from wgsextract_cli.commands.data_resources.vep import run_vep_verify
from wgsextract_cli.commands.data_resources.vep_rs_cache import verify_vep_rs_cache
from wgsextract_cli.commands.ref.managed_resources import verify_resource
from wgsextract_cli.core import gnomad_sv, runtime
from wgsextract_cli.core.errors import CodedError, WGSExtractError
from wgsextract_cli.core.results import CommandResult, fail_from_exception
from wgsextract_cli.core.tool_commands import _windows_command_line_split


def _parse_recovery_hint(message):
    match = re.search(r"To fix this, run: (wgsextract [^\n]+)", message) or re.search(
        r"(wgsextract [^\n']+)", message
    )
    assert match is not None, message
    words = shlex.split(match.group(1))
    assert words[1] == "data"
    args, _ = parse_wgsextract("data", *words[2:])
    assert args._command == "data get"
    return args


@pytest.mark.parametrize("assembly", ["GRCh38", "GRCh37"])
def test_vep_rs_cache_missing_is_prerequisite_with_data_get_hint(tmp_path, assembly):
    params = DataCheckParams(
        dataset="vep",
        engine="vep-rs",
        vep_cache=tmp_path / "cache",
        vep_version="115",
        assembly=assembly,
    )
    with pytest.raises(CodedError, match="No vep-rs cache") as error:
        verify_vep_rs_cache(params)

    result = CommandResult(command="data check")
    fail_from_exception(result, error.value)
    assert result.exit_code == 3
    assert result.error is not None
    assert result.error.kind == "missing_dependency"
    assert result.error.code == "vep_cache_missing"
    args = _parse_recovery_hint(str(error.value))
    assert args.dataset == "vep"
    assert args.engine == "vep-rs"
    assert args.vep_version == "115"
    assert args.assembly == assembly


def test_vep_rs_cache_unreadable_info_remains_failure(tmp_path):
    params = DataCheckParams(
        dataset="vep",
        engine="vep-rs",
        vep_cache=tmp_path / "cache",
        vep_version="115",
        assembly="GRCh38",
    )
    params.version_dir().mkdir(parents=True)
    (params.version_dir() / "info.json").write_text("not JSON", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="info.json is unreadable") as error:
        verify_vep_rs_cache(params)

    result = CommandResult(command="data check")
    fail_from_exception(result, error.value)
    assert result.exit_code == 1
    assert result.error is not None
    assert result.error.kind == "failure"
    assert result.error.code is None


@pytest.mark.parametrize("build", ["hg38", "hg19"])
def test_sv_frequency_missing_table_is_prerequisite_with_data_get_hint(tmp_path, build):
    root = tmp_path / "library's folder"
    params = AnnotateGnomadSvParams(input=tmp_path / "unused.vcf", ref=root)
    with pytest.raises(CodedError, match="REQUIRED DATA MISSING") as error:
        sv_frequency._tables(params, str(root), build)

    result = CommandResult(command="annotate gnomad-sv")
    fail_from_exception(result, error.value)
    assert result.exit_code == 3
    assert result.error is not None
    assert result.error.kind == "missing_dependency"
    assert result.error.code == "public_data_missing"
    args = _parse_recovery_hint(str(error.value))
    assert args.dataset == "gnomad-sv"
    assert args.ref is not None
    assert Path(args.ref) == root


@pytest.mark.parametrize(
    "source,build", [("sr", "hg38"), ("sr", "hg19"), ("lr", "hg38")]
)
def test_data_check_gnomad_sv_missing_table_is_prerequisite(tmp_path, source, build):
    root = tmp_path / "library's folder"
    root.mkdir()
    params = DataCheckParams(dataset="gnomad-sv", source=source, build=build, ref=root)
    result = api.data.check(params, check=False)

    assert result.exit_code == 3
    assert result.error is not None
    assert result.error.kind == "missing_dependency"
    assert result.error.code == "public_data_missing"
    cat = gnomad_sv.catalogue(source, build)
    assert cat is not None
    assert f"{cat.label} ({cat.build})" in result.error.message
    args = _parse_recovery_hint(result.error.message)
    assert args.dataset == "gnomad-sv"
    assert args.source == source
    assert args.build == build
    assert args.ref is not None
    assert Path(args.ref) == root
    assert list(root.iterdir()) == []


@pytest.mark.parametrize(
    ("source", "build", "damage"),
    [
        ("sr", "hg38", "table-only"),
        ("sr", "hg38", "receipt-only"),
        ("sr", "hg38", "index-only"),
        ("sr", "hg38", "missing-index"),
        ("sr", "hg38", "invalid-receipt"),
        ("sr", "hg19", "missing-index"),
        ("lr", "hg38", "missing-index"),
    ],
)
def test_data_check_gnomad_sv_incomplete_install_remains_failure(
    tmp_path, source, build, damage
):
    root = tmp_path / "library's folder"
    cat = gnomad_sv.catalogue(source, build)
    assert cat is not None
    table = gnomad_sv.folder(str(root)) / cat.table
    table.parent.mkdir(parents=True)
    if damage in ("table-only", "missing-index", "invalid-receipt"):
        table.write_bytes(b"original table")
    if damage in ("index-only", "invalid-receipt"):
        table.with_name(f"{table.name}.tbi").touch()
    if damage in ("receipt-only", "missing-index", "invalid-receipt"):
        receipt = gnomad_sv.receipt_path(table)
        receipt.write_text(
            "not JSON"
            if damage == "invalid-receipt"
            else json.dumps(
                {
                    "sources": [f.sha256 for f in cat.files],
                    "sha256": hashlib.sha256(b"original table").hexdigest(),
                }
            ),
            encoding="utf-8",
        )
    result = api.data.check(
        DataCheckParams(dataset="gnomad-sv", source=source, build=build, ref=root),
        check=False,
    )

    assert result.exit_code == 1
    assert result.error is not None
    assert result.error.kind == "failure"
    assert result.error.code is None
    assert f"{cat.label} ({cat.build})" in result.error.message
    args = _parse_recovery_hint(result.error.message)
    assert args.dataset == "gnomad-sv"
    assert args.source == source
    assert args.build == build
    assert args.ref is not None
    assert Path(args.ref) == root


@pytest.mark.parametrize(
    "source,build", [("sr", "hg38"), ("sr", "hg19"), ("lr", "hg38")]
)
@pytest.mark.parametrize("state", ["parts", "partial"])
def test_data_check_gnomad_sv_interrupted_install_remains_failure(
    tmp_path, source, build, state
):
    root = tmp_path / "library's folder"
    cat = gnomad_sv.catalogue(source, build)
    assert cat is not None
    base = gnomad_sv.folder(str(root))
    if state == "parts":
        source_file, part, stamp, _ = next(gnomad_sv.part_paths(base, cat))
        part.parent.mkdir(parents=True)
        part.write_bytes(b"completed chromosome")
        stamp.write_text(source_file.sha256, encoding="utf-8")
    else:
        base.mkdir(parents=True)
        (base / f".{cat.table}.partial").write_bytes(b"unfinished table")

    result = api.data.check(
        DataCheckParams(dataset="gnomad-sv", source=source, build=build, ref=root),
        check=False,
    )

    assert result.exit_code == 1
    assert result.error is not None
    assert result.error.kind == "failure"
    assert result.error.code is None
    assert f"{cat.label} ({cat.build}) install is damaged or incomplete" in (
        result.error.message
    )
    args = _parse_recovery_hint(result.error.message)
    assert args.dataset == "gnomad-sv"
    assert args.source == source
    assert args.build == build
    assert args.ref is not None
    assert Path(args.ref) == root


@pytest.mark.parametrize(
    "source,build", [("sr", "hg38"), ("sr", "hg19"), ("lr", "hg38")]
)
@pytest.mark.parametrize("state", ["parts", "partial"])
def test_sv_frequency_interrupted_install_remains_failure(
    tmp_path, source, build, state
):
    root = tmp_path / "library's folder"
    cat = gnomad_sv.catalogue(source, build)
    assert cat is not None
    base = gnomad_sv.folder(str(root))
    if state == "parts":
        source_file, part, stamp, _ = next(gnomad_sv.part_paths(base, cat))
        part.parent.mkdir(parents=True)
        part.write_bytes(b"completed chromosome")
        stamp.write_text(source_file.sha256, encoding="utf-8")
    else:
        base.mkdir(parents=True)
        (base / f".{cat.table}.partial").write_bytes(b"unfinished table")

    params = AnnotateGnomadSvParams(input=tmp_path / "unused.vcf", ref=root)
    with pytest.raises(WGSExtractError) as error:
        sv_frequency._tables(params, str(root), build)

    result = CommandResult(command="annotate gnomad-sv")
    fail_from_exception(result, error.value)
    assert result.exit_code == 1
    assert result.error is not None
    assert result.error.kind == "failure"
    assert result.error.code is None
    assert (
        f"The {cat.label} ({cat.build}) SV table install is damaged or incomplete: "
        "a download was interrupted"
    ) in result.error.message
    args = _parse_recovery_hint(result.error.message)
    assert args.dataset == "gnomad-sv"
    assert args.source == source
    assert args.build == build
    assert args.ref is not None
    assert Path(args.ref) == root


@pytest.mark.parametrize(
    "destination", [r"C:\Reference Library", "C:\\Reference Library\\"]
)
def test_data_check_gnomad_sv_recovery_hint_quotes_windows_path(
    tmp_path, monkeypatch, destination
):
    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
    monkeypatch.setattr(gnomad_sv, "folder", lambda reflib: tmp_path / "gnomad-sv")
    with pytest.raises(CodedError) as error:
        verify_resource(destination, "gnomad-sv", "hg38", source="lr")

    message = str(error.value)
    command = message.split("To fix this, run: ", 1)[1]
    words = _windows_command_line_split(command)
    assert words[1] == "data"
    args, _ = parse_wgsextract("data", *words[2:])
    assert args._command == "data get"
    assert args.dataset == "gnomad-sv"
    assert args.source == "lr"
    assert args.build == "hg38"
    assert args.ref == destination


def test_sv_frequency_missing_lr_hint_parses_as_data_get(tmp_path, monkeypatch, caplog):
    table = tmp_path / "custom.tsv.gz"
    table.touch()
    table.with_suffix(".gz.tbi").touch()
    # Header inspection belongs to SitesTable; no native tools are needed to
    # exercise the optional-dataset hint after choosing a custom short-read table.
    monkeypatch.setattr(
        sv_frequency.svf,
        "SitesTable",
        lambda path: SimpleNamespace(path=path, build="hg38"),
    )
    params = AnnotateGnomadSvParams(input=tmp_path / "unused.vcf", gnomad_sv_file=table)
    with caplog.at_level(logging.INFO):
        tables = sv_frequency._tables(params, str(tmp_path), "hg38")

    assert len(tables) == 1
    message = next(m for m in caplog.messages if "gnomAD-LR" in m)
    args = _parse_recovery_hint(message)
    assert args.dataset == "gnomad-sv"
    assert args.source == "lr"


@pytest.mark.parametrize(
    "source,build", [("sr", "hg38"), ("sr", "hg19"), ("lr", "hg38")]
)
@pytest.mark.parametrize("damage", ["changed", "unreadable"])
def test_sv_frequency_changed_installed_table_remains_failure(
    tmp_path, monkeypatch, source, build, damage
):
    root = tmp_path / "library's folder"
    cat = gnomad_sv.catalogue(source, build)
    assert cat is not None
    table = gnomad_sv.folder(str(root)) / cat.table
    table.parent.mkdir(parents=True)
    table.write_bytes(b"changed table")
    table.with_name(f"{table.name}.tbi").touch()
    gnomad_sv.receipt_path(table).write_text(
        json.dumps(
            {
                "sources": [f.sha256 for f in cat.files],
                "sha256": hashlib.sha256(b"original table").hexdigest(),
            }
        ),
        encoding="utf-8",
    )
    if damage == "unreadable":
        original_open = Path.open

        def open_table(path, *args, **kwargs):
            if path == table:
                raise OSError("table is unreadable")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_table)
    assert gnomad_sv.installed(str(root), source, build)
    assert gnomad_sv.installed_table(str(root), cat) is None
    params = AnnotateGnomadSvParams(input=tmp_path / "unused.vcf", ref=root)
    with pytest.raises(
        WGSExtractError, match="has changed or is unreadable since install"
    ) as error:
        sv_frequency._tables(params, str(root), build)

    result = CommandResult(command="annotate gnomad-sv")
    fail_from_exception(result, error.value)
    assert result.exit_code == 1
    assert result.error is not None
    assert result.error.kind == "failure"
    assert result.error.code is None
    assert (
        f"The {cat.label} ({cat.build}) SV table install is damaged or incomplete"
        in str(error.value)
    )
    args = _parse_recovery_hint(str(error.value))
    assert args.dataset == "gnomad-sv"
    assert args.source == source
    assert args.build == build
    assert args.ref is not None
    assert Path(args.ref) == root


@pytest.mark.parametrize("damage", ["malformed", "unreadable"])
@pytest.mark.parametrize("table_present", [False, True])
def test_sv_frequency_invalid_install_receipt_remains_failure(
    tmp_path, monkeypatch, damage, table_present
):
    root = tmp_path / "library's folder"
    cat = gnomad_sv.catalogue("sr", "hg38")
    assert cat is not None
    table = gnomad_sv.folder(str(root)) / cat.table
    table.parent.mkdir(parents=True)
    if table_present:
        table.write_bytes(b"original table")
        table.with_name(f"{table.name}.tbi").touch()
    receipt = gnomad_sv.receipt_path(table)
    receipt.write_text("not JSON", encoding="utf-8")
    if damage == "unreadable":
        receipt.write_text(
            json.dumps(
                {
                    "sources": [f.sha256 for f in cat.files],
                    "sha256": hashlib.sha256(b"original table").hexdigest(),
                }
            ),
            encoding="utf-8",
        )
        original_open = Path.open

        def open_receipt(path, *args, **kwargs):
            if path == receipt:
                raise PermissionError("receipt is unreadable")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_receipt)
    assert not gnomad_sv.installed(str(root), "sr", "hg38")
    params = AnnotateGnomadSvParams(input=tmp_path / "unused.vcf", ref=root)
    with pytest.raises(WGSExtractError, match="install is damaged") as error:
        sv_frequency._tables(params, str(root), "hg38")

    assert type(error.value) is WGSExtractError
    result = CommandResult(command="annotate gnomad-sv")
    fail_from_exception(result, error.value)
    assert result.exit_code == 1
    assert result.error is not None
    assert result.error.kind == "failure"
    assert result.error.code is None
    args = _parse_recovery_hint(str(error.value))
    assert args.dataset == "gnomad-sv"
    assert args.source == "sr"
    assert args.build == "hg38"
    assert args.ref is not None
    assert Path(args.ref) == root


@pytest.mark.parametrize("engine", ["ensembl", "vep-rs"])
@pytest.mark.parametrize("location", ["vep_cache", "ref", "both"])
def test_vep_cache_missing_hint_preserves_destination(tmp_path, engine, location):
    cache = tmp_path / "cache's folder"
    ref = tmp_path / "library's folder"
    ref.mkdir()
    params = DataCheckParams(
        dataset="vep",
        engine=engine,
        vep_cache=cache if location in ("vep_cache", "both") else None,
        ref=ref if location in ("ref", "both") else None,
        vep_version="115",
        assembly="GRCh38",
    )
    with pytest.raises(CodedError) as error:
        run_vep_verify(params)

    args = _parse_recovery_hint(str(error.value))
    if params.vep_cache is not None:
        assert args.vep_cache is not None
        assert Path(args.vep_cache) == cache
    else:
        assert args.ref is not None
        assert Path(args.ref) == ref
    recovery = DataGetParams(
        dataset=args.dataset,
        engine=args.engine,
        vep_cache=Path(args.vep_cache) if args.vep_cache else None,
        ref=Path(args.ref) if args.ref else None,
        vep_version=args.vep_version,
        species=args.species,
        assembly=args.assembly,
    )
    assert recovery.version_dir() == params.version_dir()


@pytest.mark.parametrize(
    "resource_id",
    [
        "clinvar",
        "revel",
        "cadd",
        "gerp",
        "phylop",
        "gnomad",
        "spliceai",
        "alphamissense",
        "pharmgkb",
    ],
)
def test_require_annotation_file_missing_is_prerequisite_with_data_get_hint(
    resource_id,
):
    with pytest.raises(CodedError, match="REQUIRED DATA MISSING") as error:
        require_annotation_file(None, f"vcf_{resource_id}_missing", resource_id)

    result = CommandResult(command=f"annotate {resource_id}")
    fail_from_exception(result, error.value)
    assert result.exit_code == 3
    assert result.error is not None
    assert result.error.kind == "missing_dependency"
    assert result.error.code == "public_data_missing"
    assert _parse_recovery_hint(str(error.value)).dataset == resource_id


@pytest.mark.parametrize("assembly", ["GRCh38", "GRCh37"])
def test_ensembl_cache_missing_is_prerequisite_with_data_get_hint(tmp_path, assembly):
    params = DataCheckParams(
        dataset="vep",
        engine="ensembl",
        vep_cache=tmp_path / "cache",
        vep_version="115",
        assembly=assembly,
    )
    with pytest.raises(CodedError, match="Cache directory not found") as error:
        run_vep_verify(params)

    result = CommandResult(command="data check")
    fail_from_exception(result, error.value)
    assert result.exit_code == 3
    assert result.error is not None
    assert result.error.kind == "missing_dependency"
    assert result.error.code == "vep_cache_missing"
    args = _parse_recovery_hint(str(error.value))
    assert args.dataset == "vep"
    assert args.engine == "ensembl"
    assert args.vep_version == "115"
    assert args.assembly == assembly
    assert args.species == params.species


def test_ensembl_cache_incomplete_remains_failure(tmp_path):
    params = DataCheckParams(
        dataset="vep", engine="ensembl", vep_cache=tmp_path / "cache"
    )
    params.version_dir().mkdir(parents=True)
    with pytest.raises(WGSExtractError, match="is incomplete") as error:
        run_vep_verify(params)

    result = CommandResult(command="data check")
    fail_from_exception(result, error.value)
    assert result.exit_code == 1
    assert result.error is not None
    assert result.error.kind == "failure"
    assert result.error.code is None
