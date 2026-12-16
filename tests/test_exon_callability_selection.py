"""#1880: gene selection and offline MANE discovery on fixture gVCFs."""

import gzip
import hashlib
import json
import shutil
import threading
from collections.abc import Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import bgzip_index_fast
from wgsextract_cli import api
from wgsextract_cli.core import exon_callability as ec
from wgsextract_cli.core import panel_reference, read_scope
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

CHR1_LENGTH = 248_956_422
MANE_FILENAME = "mane-grch38-v1.tsv.gz"


@pytest.fixture(autouse=True)
def _fast_htslib_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_htslib_queries(monkeypatch)


def _gvcf(source: Path, chrom: str, length: int) -> Path:
    source.write_text(
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID={chrom},length={length}>\n"
        '##ALT=<ID=NON_REF,Description="Any non-reference allele">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        f"{chrom}\t1\t.\tA\t<NON_REF>\t.\tPASS\tEND=1000\tGT:MIN_DP:GQ\t0/0:40:99\n",
        encoding="utf-8",
    )
    return Path(bgzip_index_fast(source))


@pytest.fixture(scope="module")
def _chr1_gvcf_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("exon-callability-chr1-gvcf")
    return _gvcf(root / "sample.g.vcf", "chr1", CHR1_LENGTH)


@pytest.fixture
def gvcf(_chr1_gvcf_template: Path, tmp_path: Path) -> Path:
    dest = tmp_path / _chr1_gvcf_template.name
    shutil.copy2(_chr1_gvcf_template, dest)
    shutil.copy2(f"{_chr1_gvcf_template}.tbi", f"{dest}.tbi")
    return dest


@pytest.fixture(scope="module")
def _mane_bytes() -> tuple[bytes, str]:
    rows = [
        f"#contig\tchr1\t{CHR1_LENGTH}",
        "#contig\tchr4\t190214555",
        "\t".join(ec.MODEL_COLUMNS),
        "BRCA1\tNM_007294.4\tMANE Select\t+\t1\t1\tchr1\t100\t200\t100\t200\t",
        "CYP21A2\tNM_000500.9\tMANE Select\t+\t1\t1\tchr1\t300\t400\t300\t400\t",
        "STAR\tNM_000349.3\tMANE Select\t+\t1\t1\tchr1\t500\t600\t500\t600\t",
        "HTT\tNM_002111.8\tMANE Select\t+\t1\t1\tchr4\t700\t800\t700\t800\t",
        "",
    ]
    data = gzip.compress("\n".join(rows).encode())
    return data, hashlib.sha256(data).hexdigest()


@pytest.fixture
def mane_data(monkeypatch: pytest.MonkeyPatch, _mane_bytes: tuple[bytes, str]) -> bytes:
    data, digest = _mane_bytes
    monkeypatch.setattr(panel_reference, "MANE_SHA256", digest)
    return data


@pytest.fixture
def installed_library(tmp_path: Path, mane_data: bytes) -> Path:
    (tmp_path / "ref/panel").mkdir(parents=True)
    (tmp_path / "ref/panel" / MANE_FILENAME).write_bytes(mane_data)
    return tmp_path / "ref"


def _read(outdir: Path) -> dict[str, Any]:
    return cast(
        "dict[str, Any]",
        json.loads((outdir / "exon_callability.json").read_text(encoding="utf-8")),
    )


@needs_htslib
def test_1880_cli_assesses_genes_outside_acmg_from_configured_library(
    gvcf: Path, installed_library: Path, tmp_path: Path
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(installed_library))}\n"
        'report_gene_list = "acmg-sf-3.2"\n',
        encoding="utf-8",
    )
    main([
        "health", "callability", "--config", str(config), "--vcf-input", str(gvcf),
        "--genes", "BRCA1,CYP21A2", "--genes", "STAR", "--outdir", str(tmp_path),
    ])  # fmt: skip
    document = _read(tmp_path)
    assert document["schema"] == "wgsextract.exon_callability/1"
    assert document["exon_model"]["name"] == MANE_FILENAME
    assert {gene["gene"]: gene["state"] for gene in document["genes"]} == {
        "BRCA1": "callable", "CYP21A2": "callable", "STAR": "callable",
    }  # fmt: skip


@needs_htslib
def test_1880_chr4_slice_can_use_mane_when_bundled_model_has_no_chr4(
    installed_library: Path, tmp_path: Path
) -> None:
    gvcf = _gvcf(tmp_path / "chr4.g.vcf", "chr4", 190_214_555)
    options = api.HealthCallabilityParams(vcf_input=gvcf, outdir=tmp_path)
    api.health.callability(
        replace(options, gene_list="acmg-sf-3.3", ref=tmp_path / "empty", network="off")
    )
    bundled = _read(tmp_path)
    assert bundled["exon_model"]["name"] == "exons_hg38.tsv.gz"
    assert {gene["state"] for gene in bundled["genes"]} == {"not_run"}
    api.health.callability(replace(options, genes=("HTT",), ref=installed_library))
    (gene,) = _read(tmp_path)["genes"]
    assert (gene["gene"], gene["state"]) == ("HTT", "callable")


@needs_htslib
def test_1880_panel_includes_all_resolved_group_genes_once(
    gvcf: Path, installed_library: Path, tmp_path: Path
) -> None:
    path = tmp_path / "panel.json"
    path.write_text(
        json.dumps(
            {
                "schema": "wgsextract.panel/1",
                "id": "test-panel",
                "name": "Test panel",
                "version": "1",
                "defaults": {"qualify": [{"impacts": ["HIGH"]}]},
                "groups": [
                    {"id": "one", "genes": ["HGNC:1100", "STAR"]},
                    {"id": "two", "genes": ["CYP21A2", "BRCA1", "NOT_A_GENE"]},
                ],
            }
        ),
        encoding="utf-8",
    )
    result = api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=gvcf, panel=path, ref=installed_library, outdir=tmp_path
        )
    )
    assert any(w.code == "panel_gene_unresolved" for w in result.warnings)
    document = _read(tmp_path)
    assert document["gene_list"]["id"] == "test-panel"
    assert sorted(gene["gene"] for gene in document["genes"]) == [
        "BRCA1",
        "CYP21A2",
        "STAR",
    ]


@needs_htslib
def test_1880_gene_file_accepts_hgnc_ids_and_respects_explicit_exons(
    gvcf: Path, mane_data: bytes, tmp_path: Path
) -> None:
    gene_file = tmp_path / "genes.txt"
    gene_file.write_text("HGNC:1100, star # a comment\n", encoding="utf-8")
    exons = tmp_path / "own-exons.tsv.gz"
    exons.write_bytes(mane_data)
    api.health.callability(
        api.HealthCallabilityParams(
            vcf_input=gvcf, genes=("STAR",), gene_file=gene_file, exons=exons,
            ref=tmp_path, outdir=tmp_path,
        )
    )  # fmt: skip
    document = _read(tmp_path)
    assert document["exon_model"]["name"] == exons.name
    assert sorted(gene["gene"] for gene in document["genes"]) == ["BRCA1", "STAR"]


@pytest.fixture
def mane_server(
    monkeypatch: pytest.MonkeyPatch, mane_data: bytes
) -> Iterator[list[str]]:
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path != f"/panel-reference-1/{MANE_FILENAME}":
                self.send_error(404)
                return
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(mane_data)))
            self.end_headers()
            self.wfile.write(mane_data)

        def log_message(self, fmt: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setattr(
            panel_reference,
            "PANEL_RELEASE",
            f"http://127.0.0.1:{server.server_port}/panel-reference-1/",
        )
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            yield requests
        finally:
            server.shutdown()
            thread.join(timeout=10)


@needs_htslib
def test_1880_missing_mane_stays_offline_until_explicit_download(
    gvcf: Path, mane_server: list[str], tmp_path: Path
) -> None:
    options = api.HealthCallabilityParams(
        vcf_input=gvcf, genes=("STAR",), ref=tmp_path, outdir=tmp_path
    )
    result = api.health.callability(options, check=False)
    assert result.error is not None
    assert (
        MANE_FILENAME in result.error.message and "--download" in result.error.message
    )
    assert not mane_server
    assert not (tmp_path / "exon_callability.json").exists()
    api.health.callability(replace(options, download=True, network="full"))
    assert mane_server == [f"/panel-reference-1/{MANE_FILENAME}"]
    assert _read(tmp_path)["genes"][0]["state"] == "callable"
    api.health.callability(replace(options, network="off"))
    assert len(mane_server) == 1


@needs_htslib
def test_1880_built_in_list_does_not_need_the_mane_download(
    gvcf: Path, mane_server: list[str], tmp_path: Path
) -> None:
    outdir = tmp_path / "allowed"
    outdir.mkdir()
    options = api.HealthCallabilityParams(
        vcf_input=gvcf, ref=tmp_path, outdir=outdir, download=True, network="off"
    )
    with read_scope.limited_to_folders([outdir]):
        api.health.callability(replace(options, gene_list="acmg-sf-3.3"))
        refused = api.health.callability(replace(options, genes=("STAR",)), check=False)
    assert refused.error is not None
    assert "outside allowed folders" in refused.error.message
    assert not mane_server
    assert _read(outdir)["exon_model"]["name"] == "exons_hg38.tsv.gz"


@needs_htslib
def test_1880_cli_does_not_silently_ignore_an_explicit_gene_list(
    gvcf: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        main([
            "health", "callability", "--vcf-input", str(gvcf), "--gene-list", "acmg-sf-3.3",
            "--genes", "BRCA1", "--outdir", str(tmp_path),
        ])  # fmt: skip
    assert exc.value.code != 0
    assert "--gene-list" in capsys.readouterr().err
    assert not (tmp_path / "exon_callability.json").exists()
