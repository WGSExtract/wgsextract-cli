"""Missing VEP and gnomAD-SV data hints must parse as current data commands."""

import logging
import re
import shlex
from types import SimpleNamespace

import pytest

from wgsextract_cli.api import AnnotateGnomadSvParams
from wgsextract_cli.api.data import DataCheckParams
from wgsextract_cli.cli.parser import build_parser, parse_args
from wgsextract_cli.commands.annotate import sv_frequency
from wgsextract_cli.commands.data_resources.vep_rs_cache import verify_vep_rs_cache
from wgsextract_cli.core.utils import WGSExtractError


def _parse_recovery_hint(message):
    match = re.search(r"wgsextract [^\n']+", message)
    assert match is not None, message
    words = shlex.split(match.group())
    args, _ = parse_args(*build_parser(lazy=True), words[1:])
    assert args._command == "data get"
    return args


@pytest.mark.parametrize("assembly", ["GRCh38", "GRCh37"])
def test_vep_rs_cache_missing_hint_parses_as_data_get(tmp_path, assembly):
    params = DataCheckParams(
        dataset="vep",
        engine="vep-rs",
        vep_cache=tmp_path / "cache",
        vep_version="115",
        assembly=assembly,
    )
    with pytest.raises(WGSExtractError, match="No vep-rs cache") as error:
        verify_vep_rs_cache(params)

    args = _parse_recovery_hint(str(error.value))
    assert args.dataset == "vep"
    assert args.engine == "vep-rs"
    assert args.vep_version == "115"
    assert args.assembly == assembly


@pytest.mark.parametrize("build", ["hg38", "hg19"])
def test_sv_frequency_missing_table_hint_parses_as_data_get(tmp_path, build):
    params = AnnotateGnomadSvParams(input=tmp_path / "unused.vcf")
    with pytest.raises(WGSExtractError, match="REQUIRED DATA MISSING") as error:
        sv_frequency._tables(params, str(tmp_path), build)

    args = _parse_recovery_hint(str(error.value))
    assert args.dataset == "gnomad-sv"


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
