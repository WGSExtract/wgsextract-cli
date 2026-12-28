"""Pinned GTEx installation and offline exact-ALT associations (#1662, #1669)."""

import csv
import gzip
import hashlib
import io
import json
import os
import shutil
import signal
import sqlite3
import stat
import sys
import tarfile
from contextlib import closing
from pathlib import Path

import pytest

try:
    import pysam as _pysam
except ImportError:
    _pysam = None

from tests.cli_helpers import run_cli
from tests.fakes.in_process_cli import (
    install_in_process_cli_children,
    run_cli_in_process,
)
from tests.http_server import RangeServer, serving
from tests.server_helpers import _serve
from tests.vcf_annotation_helpers import REVEL_HEADER, _query, _tsv
from wgsextract_cli import api
from wgsextract_cli.commands.annotate.gtex import grch38_reference
from wgsextract_cli.commands.tools.needs import check_command
from wgsextract_cli.core import (
    execution_context,
    gtex_data,
    gtex_matches,
    read_scope,
    resource_releases,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.ref_library.assets import reference_dict_path
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import popen, run_command


@pytest.fixture(autouse=True)
def _in_process_cli_children(monkeypatch: pytest.MonkeyPatch) -> None:
    install_in_process_cli_children(monkeypatch)


def _reset_server(server: RangeServer, name: str, payload: bytes) -> None:
    server.drain()
    server.files = {name: payload}
    server.etags = False
    server.requests.clear()
    server.raw_requests.clear()
    server.client_ports.clear()
    server.get_paths.clear()
    server.paths.clear()


@pytest.fixture(scope="module")
def _gtex_bundle_server():
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    schema = pa.schema(
        [
            ("phenotype_id", pa.string()), ("gene_name", pa.string()),
            ("biotype", pa.string()), ("variant_id", pa.string()),
            ("pip", pa.float32()), ("af", pa.float32()), ("cs_id", pa.int32()),
            ("cs_size", pa.int64()), ("afc", pa.float32()), ("afc_se", pa.float32()),
        ]
    )  # fmt: skip
    records = {
        "Whole_Blood": [
            ("ENSG00000000001.2", "GENE1", "chr1_10_A_C_b38", 0.75, 1, -0.5),
            ("ENSG00000000002.1", "GENE2", "chr1_10_A_C_b38", 0.25, 2, None),
            ("ENSG00000000001.2", "GENE1", "chr1_10_A_G_b38", 0.5, 2, 0.25),
            ("ENSG00000000001.2", "GENE1", "chr1_20_A_AT_b38", 1.0, 1, 0.75),
            ("ENSG00000000001.2", "GENE1", "chr1_30_G_C_b38", 0.5, 1, 1.5),
        ],
        "Brain_Spinal_cord_cervical_c-1": [
            ("ENSG00000000001.2", "GENE1", "chr1_10_A_C_b38", 0.5, 1, 0.5)
        ],
    }
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for tissue, rows in records.items():
            sink = io.BytesIO()
            pq.write_table(
                pa.Table.from_pylist(
                    [
                        {
                            "phenotype_id": gene, "gene_name": symbol, "biotype": "protein_coding",
                            "variant_id": variant, "pip": pip, "af": 0.25, "cs_id": cs,
                            "cs_size": 3, "afc": afc, "afc_se": None,
                        }
                        for gene, symbol, variant, pip, cs, afc in rows
                    ],
                    schema=schema,
                ),
                sink,
            )  # fmt: skip
            member = tarfile.TarInfo(f"{tissue}.v10.eQTLs.SuSiE_summary.parquet")
            member.size = sink.tell()
            sink.seek(0)
            tar.addfile(member, sink)
    payload = archive.getvalue()
    name = "GTEx_v10_SuSiE_eQTL.tar"
    digest = hashlib.sha256(payload).hexdigest()
    with serving(data=None, files={name: payload}) as server:
        yield server, name, payload, digest


@pytest.fixture
def gtex_bundle(_gtex_bundle_server, monkeypatch):
    server, name, payload, digest = _gtex_bundle_server
    _reset_server(server, name, payload)
    entry = resource_releases.pinned_resource("gtex", "hg38")
    monkeypatch.setitem(entry, "upstream_url", server.url_for(name))
    monkeypatch.setitem(entry, "sha256", digest)
    try:
        yield server, name
    finally:
        _reset_server(server, name, payload)


@pytest.fixture(scope="module")
def _installed_gtex_template(tmp_path_factory, _gtex_bundle_server):
    server, name, payload, digest = _gtex_bundle_server
    _reset_server(server, name, payload)
    template = tmp_path_factory.mktemp("gtex_installed_template") / "library"
    entry = resource_releases.pinned_resource("gtex", "hg38")
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(entry, "upstream_url", server.url_for(name))
        mp.setitem(entry, "sha256", digest)
        result = api.data.get(api.DataGetParams(dataset="gtex", ref=template))
    (track,) = (file.path for file in result.outputs if file.role == "gtex_track")
    assert Path(track) == gtex_data.path(str(template))
    _reset_server(server, name, payload)
    return template


@pytest.fixture
def installed_gtex_library(tmp_path, gtex_bundle, _installed_gtex_template):
    del gtex_bundle
    library = tmp_path / "library"
    shutil.copytree(_installed_gtex_template, library)
    return library


def _vcf_pos_ref_alt(vcf_path: Path) -> list[str]:
    if _pysam is not None:
        with _pysam.VariantFile(str(vcf_path)) as vf:
            assert len(vf.header.samples) == 0
            return [
                f"{record.pos}\t{record.ref}\t"
                f"{','.join(record.alts) if record.alts else '.'}"
                for record in vf
            ]
    return run_command(
        ["bcftools", "query", "-f", r"%POS\t%REF\t%ALT\n", vcf_path],
        capture_output=True,
    ).stdout.splitlines()


@pytest.fixture
def sample(tmp_path: Path) -> Path:
    input_vcf = tmp_path / "input.vcf"
    input_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t10\t.\tA\tG,*,C,T\t.\tPASS\t.\n"
        "1\t10\t.\tC\tA\t.\tPASS\t.\n"
        "1\t19\t.\tCA\tCAT\t.\tPASS\t.\n"
        "1\t20\t.\tA\tAT\t.\tPASS\t.\n"
        "1\t30\t.\tG\t<NON_REF>\t.\tPASS\t.\n",
        encoding="utf-8",
        newline="\n",
    )
    return input_vcf


@pytest.fixture(scope="module")
def _pairs_bundle_server():
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    sink = io.BytesIO()
    pq.write_table(
        pa.table(
            {
                "gene_id": ["ENSG1.2", "ENSG2.1", "ENSG1.2"],
                "variant_id": [
                    "chr1_10_A_C_b38",
                    "chr1_10_A_C_b38",
                    "chr1_20_A_AT_b38",
                ],
                "pval_nominal": [0.002, 0.001, 0.00005],
                "slope": pa.array([-0.5, 0.25, 1.5], type=pa.float32()),
                "slope_se": pa.array([0.125, 0.125, 0.25], type=pa.float32()),
                "pval_nominal_threshold": [0.002, 0.002, 0.002],
            }
        ),
        sink,
    )
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        directory = "GTEx_Analysis_v10_eQTL_updated"
        root = tarfile.TarInfo(directory)
        root.type = tarfile.DIRTYPE
        tar.addfile(root)
        for tissue, second_threshold in (("Whole_Blood", "0.0004"), ("Liver", "0.002")):
            egenes = gzip.compress(
                (
                    "gene_id\tgene_name\tpval_nominal_threshold\n"
                    "ENSG1.2\tGENE1\t0.002\n"
                    f"ENSG2.1\tGENE2\t{second_threshold}\n"
                ).encode()
            )
            for suffix, payload in (
                ("eGenes.txt.gz", egenes),
                ("eQTLs.signif_pairs.parquet", sink.getvalue()),
            ):
                member = tarfile.TarInfo(f"{directory}/{tissue}.v10.{suffix}")
                member.size = len(payload)
                tar.addfile(member, io.BytesIO(payload))
    payload = archive.getvalue()
    name = "GTEx_Analysis_v10_eQTL.tar"
    digest = hashlib.sha256(payload).hexdigest()
    with serving(data=None, files={name: payload}) as server:
        yield server, name, payload, digest


@pytest.fixture
def pairs_bundle(_pairs_bundle_server, monkeypatch):
    server, name, payload, digest = _pairs_bundle_server
    _reset_server(server, name, payload)
    entry = resource_releases.pinned_resource("gtex-pairs", "hg38")
    monkeypatch.setitem(entry, "upstream_url", server.url_for(name))
    monkeypatch.setitem(entry, "sha256", digest)
    try:
        yield server, name
    finally:
        _reset_server(server, name, payload)


def test_1669_pair_install_and_ref_needs_are_tissue_specific(
    tmp_path, sample, pairs_bundle
):
    server, _ = pairs_bundle
    library = tmp_path / "library"
    tissue = "Whole_Blood"
    args = [
        "annotate", "chain", "--annotations", "gtex", "--input", str(sample),
        "--ref", str(library), "--pairs", tissue,
    ]  # fmt: skip
    (need,) = check_command(args)
    assert need.id == "gtex-pairs"
    assert (need.install_arguments or [])[:3] == ["data", "get", "gtex"]
    assert (need.install_arguments or [])[-2:] == ["--pairs", tissue]
    with pytest.raises(api.CommandFailed, match=r"data get gtex.*--pairs Whole_Blood"):
        api.annotate.gtex(
            api.AnnotateGtexParams(input=sample, ref=library, pairs=tissue)
        )
    assert not server.requests

    installed = api.data.get(
        api.DataGetParams(dataset="gtex", ref=library, pairs=tissue)
    )
    assert installed.details["gtex_source"]["tissue"] == tissue
    requests = list(server.requests)
    assert requests
    assert not check_command(args)
    api.data.check(
        api.DataCheckParams(dataset="gtex", ref=library, pairs=tissue, network="off")
    )
    with pytest.raises(api.CommandFailed, match=r"data get gtex.*--pairs Liver"):
        api.data.check(
            api.DataCheckParams(
                dataset="gtex", ref=library, pairs="Liver", network="off"
            )
        )
    assert server.requests == requests


@pytest.mark.parametrize("chain", [False, True])
def test_1669_pairs_are_exact_alt_and_use_the_egene_threshold(
    tmp_path, sample, pairs_bundle, chain
):
    library = tmp_path / "library"
    tissue = "Whole_Blood"
    api.data.get(api.DataGetParams(dataset="gtex", ref=library, pairs=tissue))
    before = sample.read_bytes()
    common = {
        "input": sample, "ref": library, "outdir": tmp_path, "network": "off",
        "pairs": tissue,
    }  # fmt: skip
    if chain:
        result = api.annotate.chain(
            api.AnnotateChainParams(**common, annotations="gtex", region="1:10-10")
        )
    else:
        result = api.annotate.gtex(api.AnnotateGtexParams(**common))
    assert sample.read_bytes() == before
    filename = ("chain_" if chain else "") + "gtex_eqtl_pairs.tsv"
    with (tmp_path / filename).open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    expected = [
        ("10", "C", "3", "ENSG1.2", "0.002", "-0.5", "0.125", "0.002", "1"),
        ("10", "C", "3", "ENSG2.1", "0.001", "0.25", "0.125", "0.0004", "0"),
    ]
    if not chain:
        expected.extend(
            [
                ("19", "CAT", "1", "ENSG1.2", "5e-05", "1.5", "0.25", "0.002", "1"),
                ("20", "AT", "1", "ENSG1.2", "5e-05", "1.5", "0.25", "0.002", "1"),
            ]
        )
    assert [
        (
            row["pos"], row["alt"], row["alt_index"], row["gene_id"], row["pval_nominal"],
            row["slope"], row["slope_se"], row["pval_nominal_threshold"], row["passes_threshold"],
        )
        for row in rows
    ] == expected  # fmt: skip
    assert {row["tissue"] for row in rows} == {tissue}
    assert result.metrics["gtex_associations"] == len(expected)
    assert any(item.id == "gtex-pairs" for item in result.resources)


def test_1669_chain_pair_sidecar_cannot_replace_input(tmp_path, sample):
    collision = tmp_path / "chain_gtex_eqtl_pairs.tsv"
    source = sample.read_bytes()
    sample.rename(collision)
    with pytest.raises(
        api.CommandFailed, match=r"chain_gtex_eqtl_pairs\.tsv.*overwrite an input"
    ):
        api.annotate.chain(
            api.AnnotateChainParams(
                input=collision,
                ref=tmp_path,
                outdir=tmp_path,
                annotations="gtex",
                pairs="Whole_Blood",
                network="off",
            )  # fmt: skip
        )
    assert collision.read_bytes() == source


def test_1662_ref_gtex_needs_explicit_download(
    tmp_path, sample, gtex_bundle, monkeypatch
):
    server, name = gtex_bundle
    library = tmp_path / "library"
    params = api.DataCheckParams(dataset="gtex", ref=library)
    with pytest.raises(api.CommandFailed, match=r"data get gtex"):
        api.data.check(params)
    with pytest.raises(api.CommandFailed, match=r"data get gtex"):
        api.annotate.gtex(api.AnnotateGtexParams(input=sample, ref=library))
    for operation in (["gtex"], ["chain", "--annotations", "gtex"]):
        rc, stdout, err = run_cli_in_process(
            [
                "--json", "tools", "needs", "--", "annotate", *operation,
                "--input", str(sample), "--ref", str(library),
            ]
        )  # fmt: skip
        assert rc == 0, err
        (need,) = json.loads(stdout)["details"]["missing"]
        assert need["id"] == "gtex" and need["installArguments"][:3] == [
            "data",
            "get",
            "gtex",
        ]
    assert not server.requests
    install = api.data.get(api.DataGetParams(dataset="gtex", ref=library))
    assert name in server.get_paths
    assert install.details["gtex_source"]["source_url"] == server.url_for(name)
    server.requests.clear()
    api.data.check(api.DataCheckParams(dataset="gtex", ref=library, network="off"))
    status = api.ref.status(api.RefStatusParams(ref=library, network="off"))
    assert status.details["gtex"]["installed"]
    fasta = tmp_path / "external" / "GRCh38.fa"
    fasta.parent.mkdir()
    fasta.write_text(">chr1\nA\n", encoding="utf-8", newline="\n")
    monkeypatch.setitem(settings, "reference_library", str(library))
    status = api.ref.status(api.RefStatusParams(ref=fasta, network="off"))
    assert status.details["gtex"]["installed"]
    library_fasta = library / "GRCh38.fa"
    fasta.rename(library_fasta)
    monkeypatch.setitem(settings, "reference_library", None)
    monkeypatch.setitem(settings, "reference_fasta", str(library_fasta))
    status = api.ref.status(api.RefStatusParams(network="off"))
    assert status.details["gtex"]["installed"]
    assert not server.requests


def test_2128_gtex_estimate_only_sizes_a_missing_track(tmp_path, gtex_bundle):
    source, name = gtex_bundle
    size = len(source.files[name])
    (tmp_path / CACHE_FILE).write_text(
        json.dumps({source.url_for(name): {"bytes": size, "fetched_at": 1}}),
        encoding="utf-8",
    )
    request = {
        "op": "data/get",
        "params": {"dataset": "gtex", "ref": str(tmp_path)},
    }
    with _serve(tmp_path, [tmp_path], in_process=True) as client:
        status, missing = client.request("POST", "/estimate", request)
        assert status == 200 and missing["download_bytes"] == size
        assert not source.requests

        api.data.get(api.DataGetParams(dataset="gtex", ref=tmp_path))
        source.requests.clear()
        status, installed = client.request("POST", "/estimate", request)
        assert status == 200 and installed["download_bytes"] == 0

        gtex_data.receipt_path(gtex_data.path(str(tmp_path))).write_text(
            "broken", encoding="utf-8"
        )
        status, uncertain = client.request("POST", "/estimate", request)
        assert status == 200 and uncertain["download_bytes"] is None
        assert not source.requests


def test_2002_gtex_install_reuses_a_partial_from_the_same_source(tmp_path, gtex_bundle):
    server, name = gtex_bundle
    table = gtex_data.path(str(tmp_path))
    server.etags = True
    kept = server.files[name][:2048]
    server.leave_partial(server.url_for(name), table, kept)
    result = api.data.get(api.DataGetParams(dataset="gtex", ref=tmp_path))
    assert result.status == "ok" and table.is_file()
    assert f"bytes={len(kept)}-" in server.gets()


@pytest.mark.parametrize("mode", ["standalone", "chain", "scoped-screen-chain"])
def test_1662_exact_alt_retains_tissue_gene_set_and_effect(
    tmp_path, sample, gtex_bundle, installed_gtex_library, mode
):
    server, _ = gtex_bundle
    library = installed_gtex_library
    output = tmp_path / "annotation"
    original = sample.read_bytes()
    common = {"input": sample, "ref": library, "outdir": output, "network": "off"}
    if mode == "standalone":
        result = api.annotate.gtex(api.AnnotateGtexParams(**common))
    else:
        annotations, region = "gtex", None
        if mode == "scoped-screen-chain":
            bed = tmp_path / "screen.bed"
            bed.write_text(
                "chr1\t9\t10\tEH38D1\tEH38E1\tPLS\n", encoding="utf-8", newline="\n"
            )
            api.data.get(api.DataGetParams(dataset="regulatory", ref=library, bed=bed))
            annotations, region = "gtex,regulatory", "1:10-10"
        result = api.annotate.chain(
            api.AnnotateChainParams(**common, annotations=annotations, region=region)
        )
        variants_seen = _vcf_pos_ref_alt(output / "chain_annotated.vcf.gz")
        assert variants_seen[:2] == ["10\tA\tG,*,C,T", "10\tC\tA"]
        if mode == "scoped-screen-chain":
            assert len(variants_seen) == 2
        else:
            assert "20\tA\tAT" in variants_seen
    assert sample.read_bytes() == original
    filename = "gtex_eqtl.tsv" if mode == "standalone" else "chain_gtex_eqtl.tsv"
    sidecar = output / filename
    with sidecar.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    hits = [
        (
            row["pos"], row["ref"], row["alt"], row["alt_index"], row["tissue"],
            row["gene_id"], row["credible_set"], row["pip"], row["afc"],
        )
        for row in rows
    ]  # fmt: skip
    expected = [
        ("10", "A", "G", "1", "Whole_Blood", "ENSG00000000001.2", "2", "0.5", "0.25"),
        ("10", "A", "C", "3", "Whole_Blood", "ENSG00000000001.2", "1", "0.75", "-0.5"),
        ("10", "A", "C", "3", "Whole_Blood", "ENSG00000000002.1", "2", "0.25", ""),
        (
            "10", "A", "C", "3", "Brain_Spinal_cord_cervical_c-1",
            "ENSG00000000001.2", "1", "0.5", "0.5",
        ),
    ]  # fmt: skip
    if mode != "scoped-screen-chain":
        expected.extend(
            [
                (
                    "19",
                    "CA",
                    "CAT",
                    "1",
                    "Whole_Blood",
                    "ENSG00000000001.2",
                    "1",
                    "1.0",
                    "0.75",
                ),
                (
                    "20",
                    "A",
                    "AT",
                    "1",
                    "Whole_Blood",
                    "ENSG00000000001.2",
                    "1",
                    "1.0",
                    "0.75",
                ),
            ]
        )
    assert hits == expected
    assert result.metrics["gtex_associations"] == len(expected)
    assert any(
        item.id == "gtex" and item.release_basis == "pinned_sha256"
        for item in result.resources
    )
    if mode == "chain":
        journal = json.loads(
            (output / "chain_annotate.steps.json").read_text(encoding="utf-8")
        )
        assert journal["steps"]["gtex"]["status"] == "complete"
        assert [(step["step"], step["action"]) for step in result.details["steps"]] == [
            ("gtex", "run")
        ]
        rerun = api.annotate.chain(
            api.AnnotateChainParams(**common, annotations="gtex")
        )
        assert rerun.details["steps"][0]["action"] == "skip"
        assert rerun.metrics["gtex_associations"] == len(expected)
    if mode == "scoped-screen-chain":
        previous_sidecar = sidecar.read_bytes()
        api.annotate.gtex(api.AnnotateGtexParams(**common))
        api.annotate.chain(
            api.AnnotateChainParams(
                **common, annotations="regulatory", region="1:20-20"
            )
        )
        assert sidecar.read_bytes() == previous_sidecar
        assert (output / "gtex_eqtl.tsv").is_file()
        sidecar.write_bytes(b"User data, not a GTEx output\n")
        api.annotate.chain(api.AnnotateChainParams(**common, annotations="regulatory"))
        assert sidecar.read_bytes() == b"User data, not a GTEx output\n"
    assert not server.requests


@pytest.mark.parametrize("linked", [False, True], ids=["direct", "hardlink"])
def test_1662_chain_refuses_to_delete_a_configured_phylop_input(
    tmp_path, sample, installed_gtex_library, monkeypatch, linked
):
    library = installed_gtex_library
    common = {"input": sample, "ref": library, "outdir": tmp_path, "network": "off"}
    api.annotate.chain(api.AnnotateChainParams(**common, annotations="gtex"))
    sidecar = tmp_path / "chain_gtex_eqtl.tsv"
    phylop = b"#Chr\tStart\tEnd\tScore\n1\t10\t10\t3.0\n"
    sidecar.unlink()
    sidecar.write_bytes(phylop)
    source = sidecar
    if linked:
        source = tmp_path / "configured-phylop.tsv"
        try:
            os.link(sidecar, source)
        except OSError:
            pytest.skip("hardlinks are unavailable")
    monkeypatch.setitem(settings, "phylop_tsv_path", str(source))
    with pytest.raises(
        api.CommandFailed, match=r"chain_gtex_eqtl\.tsv.*overwrite an input"
    ):
        api.annotate.chain(api.AnnotateChainParams(**common, annotations="phylop"))
    assert sidecar.read_bytes() == source.read_bytes() == phylop


def test_gtex_chain_retires_short_vcf_indexes(tmp_path, sample, installed_gtex_library):
    final = tmp_path / "chain_annotated.vcf.gz"
    final.write_bytes(b"old VCF")
    stale = final.with_suffix(".csi")
    stale.write_bytes(b"old index")
    api.annotate.chain(
        api.AnnotateChainParams(
            input=sample,
            ref=installed_gtex_library,
            outdir=tmp_path,
            annotations="gtex",
            network="off",
        )
    )
    assert not stale.exists()
    assert Path(f"{final}.tbi").is_file()


def test_1662_failed_gtex_chain_rebuild_keeps_sidecar_and_can_retry(
    tmp_path, sample, installed_gtex_library
):
    library = installed_gtex_library
    install = api.DataGetParams(dataset="gtex", ref=library)
    out = tmp_path / "chain"
    common = {
        "input": sample, "ref": library, "outdir": out, "annotations": "gtex",
        "network": "off",
    }  # fmt: skip
    api.annotate.chain(api.AnnotateChainParams(**common))
    sidecar = out / "chain_gtex_eqtl.tsv"
    final = out / "chain_annotated.vcf.gz"
    previous_sidecar, previous_vcf = sidecar.read_bytes(), final.read_bytes()
    status = api.ref.status(api.RefStatusParams(ref=library))
    with closing(sqlite3.connect(status.details["gtex"]["file"])) as db, db:
        db.execute("UPDATE association SET pip=0.25 WHERE pos=20")

    with pytest.raises(api.CommandFailed, match="missing or damaged"):
        api.annotate.chain(
            api.AnnotateChainParams(**common, region="1:10-10", force_steps=("gtex",))
        )
    assert sidecar.read_bytes() == previous_sidecar
    assert final.read_bytes() == previous_vcf

    api.data.get(install)
    retry = api.annotate.chain(api.AnnotateChainParams(**common, region="1:10-10"))
    assert retry.metrics["gtex_associations"] == 4
    assert sidecar.read_bytes() != previous_sidecar


@pytest.mark.parametrize("failure", ["wrong-build", "corrupt-track"])
def test_1887_failed_gtex_does_not_block_completed_vcf_steps(
    tmp_path, sample, gtex_bundle, installed_gtex_library, monkeypatch, failure
):
    server, _ = gtex_bundle
    library = installed_gtex_library
    revel = _tsv(tmp_path / "revel.tsv.gz", REVEL_HEADER, ["1 10 10 A G 0.9"])
    monkeypatch.setitem(settings, "revel_tsv_path", revel)
    out = tmp_path / "chain"
    sidecar = out / "chain_gtex_eqtl.tsv"
    common = {
        "input": sample, "ref": library, "outdir": out, "annotations": "revel,gtex",
        "network": "off",
    }  # fmt: skip
    if failure == "wrong-build":
        sample.write_text(
            sample.read_text(encoding="utf-8").replace("248956422", "249250621"),
            encoding="utf-8",
        )
        out.mkdir()
        sidecar.write_text("unrelated user file\n", encoding="utf-8")
    else:
        api.annotate.chain(api.AnnotateChainParams(**common))
        assert sidecar.is_file()
        status = api.ref.status(api.RefStatusParams(ref=library))
        with closing(sqlite3.connect(status.details["gtex"]["file"])) as db, db:
            db.execute("UPDATE association SET pip=0.25 WHERE pos=20")
    requests = list(server.requests)
    result = api.annotate.chain(
        api.AnnotateChainParams(**common, continue_on_error=True)
    )
    assert result.status == "ok"
    assert result.metrics["annotations_applied"] == "revel"
    assert result.metrics["annotations_failed"] == 1
    (warning,) = [item for item in result.warnings if item.code == "annotation_failed"]
    assert warning.details["annotation"] == "gtex"
    if failure == "wrong-build":
        assert sidecar.read_text(encoding="utf-8") == "unrelated user file\n"
        assert any(item.code == "stale_gtex_sidecar" for item in result.warnings)
    else:
        assert not sidecar.exists()
    assert "0.9" in _query(out / "chain_annotated.vcf.gz", "%REVEL\n")
    assert server.requests == requests


def test_1887_denied_track_is_fatal_in_best_effort_mode(tmp_path, sample):
    library = tmp_path / "library"
    out = tmp_path / "chain"
    track = gtex_data.path(str(library))
    with read_scope.limited_to(lambda path: Path(path) != track):
        result = api.annotate.chain(api.AnnotateChainParams(
            input=sample, ref=library, outdir=out, annotations="gtex",
            network="off", continue_on_error=True,
        ), check=False)  # fmt: skip
    assert result.status == "failed"
    assert result.error and "outside allowed reference folders" in result.error.message
    assert not (out / "chain_annotated.vcf.gz").exists()


def test_1887_stopped_gtex_query_cancels_the_chain(
    tmp_path, sample, installed_gtex_library, monkeypatch
):
    library = installed_gtex_library
    revel = _tsv(tmp_path / "revel.tsv.gz", REVEL_HEADER, ["1 10 10 A G 0.9"])
    monkeypatch.setitem(settings, "revel_tsv_path", revel)
    if os.name == "nt":
        stop = "import ctypes; ctypes.windll.kernel32.ExitProcess(0xC000013A)"
        expected = 128 + signal.SIGINT
    else:
        stop = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
        expected = 128 + signal.SIGTERM
    stopped_record = "print('chr1\\t10', end='', flush=True); " + stop

    def stopped_query(_args, **kwargs):
        return popen([sys.executable, "-c", stopped_record], **kwargs)

    monkeypatch.setattr(gtex_matches, "popen", stopped_query)
    out = tmp_path / "chain"
    result = api.annotate.chain(api.AnnotateChainParams(
        input=sample, ref=library, outdir=out, annotations="revel,gtex",
        network="off", continue_on_error=True,
    ), check=False)  # fmt: skip
    assert result.status == "cancelled"
    assert result.exit_code == expected
    assert not (out / "chain_annotated.vcf.gz").exists()


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX file modes")
@pytest.mark.parametrize("chain", [False, True], ids=["standalone", "chain"])
def test_1662_gtex_rebuild_keeps_private_sidecar_mode(
    tmp_path, sample, installed_gtex_library, chain
):
    library = installed_gtex_library
    common = {"input": sample, "ref": library, "outdir": tmp_path, "network": "off"}
    sidecar = tmp_path / ("chain_gtex_eqtl.tsv" if chain else "gtex_eqtl.tsv")
    previous_umask = os.umask(0o022)
    try:
        if chain:
            api.annotate.chain(api.AnnotateChainParams(**common, annotations="gtex"))
        else:
            api.annotate.gtex(api.AnnotateGtexParams(**common))
        assert stat.S_IMODE(sidecar.stat().st_mode) == 0o644
        sidecar.chmod(0o600)
        if chain:
            api.annotate.chain(
                api.AnnotateChainParams(
                    **common, annotations="gtex", force_steps=("gtex",)
                )
            )
        else:
            api.annotate.gtex(api.AnnotateGtexParams(**common))
        assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    finally:
        os.umask(previous_umask)


def test_1662_failed_sidecar_rename_rolls_back_the_chain_vcf(
    tmp_path, sample, installed_gtex_library, monkeypatch
):
    library = installed_gtex_library
    out = tmp_path / "chain"
    common = {
        "input": sample, "ref": library, "outdir": out, "annotations": "gtex",
        "network": "off",
    }  # fmt: skip
    api.annotate.chain(api.AnnotateChainParams(**common))
    final = out / "chain_annotated.vcf.gz"
    index = final.with_suffix(".gz.tbi")
    sidecar = out / "chain_gtex_eqtl.tsv"
    previous = {p: p.read_bytes() for p in (final, index, sidecar)}
    replace = os.replace

    def deny_sidecar_replace(src, dest, *args, **kwargs):
        if Path(dest) == sidecar:
            raise PermissionError("The sidecar is locked.")
        return replace(src, dest, *args, **kwargs)

    with monkeypatch.context() as fs:
        fs.setattr(os, "replace", deny_sidecar_replace)
        with pytest.raises(api.CommandFailed, match="The sidecar is locked"):
            api.annotate.chain(api.AnnotateChainParams(**common, region="1:10-10"))
    assert {p: p.read_bytes() for p in previous} == previous
    retry = api.annotate.chain(api.AnnotateChainParams(**common, region="1:10-10"))
    assert retry.metrics["gtex_associations"] == 4


def test_1662_gtex_bad_checksum_does_not_install(tmp_path, gtex_bundle):
    server, name = gtex_bundle
    library = tmp_path / "library"
    server.files[name] += b"corrupt"
    with pytest.raises(api.CommandFailed, match="SHA-256"):
        api.data.get(api.DataGetParams(dataset="gtex", ref=library))
    status = api.ref.status(api.RefStatusParams(ref=library))
    assert not status.details["gtex"]["installed"]
    assert not Path(status.details["gtex"]["file"]).exists()


@pytest.mark.parametrize(
    "corruption", ["missing-association", "changed-pip", "missing-checksum"]
)
def test_1662_ref_gtex_rejects_and_repairs_corruption(
    tmp_path, sample, installed_gtex_library, corruption
):
    library = installed_gtex_library
    install = api.DataGetParams(dataset="gtex", ref=library)
    status = api.ref.status(api.RefStatusParams(ref=library))
    track = Path(status.details["gtex"]["file"])
    if corruption == "missing-checksum":
        track.with_suffix(".sqlite.json").unlink()
    else:
        with closing(sqlite3.connect(track)) as db, db:
            if corruption == "missing-association":
                db.execute("DELETE FROM association WHERE pos=20")
            else:
                db.execute("UPDATE association SET pip=0.25 WHERE pos=20")
    with pytest.raises(api.CommandFailed, match=r"missing or damaged"):
        api.data.check(api.DataCheckParams(dataset="gtex", ref=library, network="off"))
    annotate = api.AnnotateGtexParams(
        input=sample, ref=library, outdir=tmp_path, network="off"
    )
    with pytest.raises(api.CommandFailed, match=r"missing or damaged"):
        api.annotate.gtex(annotate)
    assert not (tmp_path / "gtex_eqtl.tsv").exists()
    api.data.get(install)
    result = api.annotate.gtex(annotate)
    assert result.metrics["gtex_associations"] == 6
    with (tmp_path / "gtex_eqtl.tsv").open(encoding="utf-8", newline="") as stream:
        (repaired,) = (
            row for row in csv.DictReader(stream, delimiter="\t") if row["pos"] == "20"
        )
    assert repaired["pip"] == "1.0"


def test_1682_ref_needs_agrees_with_gtex_when_an_association_is_deleted(
    sample: Path, installed_gtex_library: Path
) -> None:
    library = installed_gtex_library
    track = gtex_data.path(str(library))
    args = [
        "annotate", "gtex", "--input", str(sample), "--ref", str(library),
    ]  # fmt: skip
    assert not check_command(args)

    with closing(sqlite3.connect(track)) as db, db:
        db.execute("DELETE FROM association WHERE pos=20")

    (need,) = check_command(args)
    assert need.id == "gtex" and (need.install_arguments or [])[:3] == [
        "data",
        "get",
        "gtex",
    ]
    with pytest.raises(api.CommandFailed, match=r"missing or damaged"):
        api.annotate.gtex(
            api.AnnotateGtexParams(input=sample, ref=library, network="off")
        )


def test_1662_gtex_refuses_grch37_without_replacing_sidecar(tmp_path, sample):
    sample.write_text(
        sample.read_text(encoding="utf-8").replace("248956422", "249250621"),
        encoding="utf-8",
        newline="\n",
    )
    old = tmp_path / "gtex_eqtl.tsv"
    old.write_text("previous successful output\n", encoding="utf-8", newline="\n")
    with pytest.raises(
        api.CommandFailed, match="GTEx annotation requires a GRCh38 VCF"
    ):
        api.annotate.gtex(
            api.AnnotateGtexParams(input=sample, ref=tmp_path, network="off")
        )
    assert old.read_text(encoding="utf-8") == "previous successful output\n"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires named pipes")
def test_1662_ref_status_refuses_a_non_file_receipt(installed_gtex_library):
    library = installed_gtex_library
    status = api.ref.status(api.RefStatusParams(ref=library))
    receipt = Path(status.details["gtex"]["file"]).with_suffix(".sqlite.json")
    receipt.unlink()
    os.mkfifo(receipt)
    rc, stdout, err = run_cli(
        ["--json", "ref", "status", "--ref", str(library)], timeout=15
    )
    assert rc == 0, err
    assert not json.loads(stdout)["details"]["gtex"]["installed"]


def test_2639_gtex_normalizes_multiallelic_and_unnormalized_indels(
    tmp_path: Path,
) -> None:
    """#2639: GTEx matching trims multiallelic-padded SNPs/indels to their
    parsimonious minimal representation and left-aligns repeat indels against
    an indexed GRCh38 FASTA when available."""
    db_path = tmp_path / "gtex.sqlite"
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript(
            """
            CREATE TABLE association (
                chrom TEXT, pos INTEGER, ref TEXT, alt TEXT, ordinal INTEGER,
                tissue TEXT, gene TEXT, gene_name TEXT, cs INTEGER, pip REAL, afc REAL,
                PRIMARY KEY (chrom, pos, ref, alt, ordinal)
            ) WITHOUT ROWID;
            """
        )
        db.executemany(
            "INSERT INTO association VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("chr1", 10, "C", "T", 1, "Whole_Blood", "ENSG1", "G1", 1, 0.8, 0.4),
                ("chr1", 20, "AT", "A", 2, "Whole_Blood", "ENSG2", "G2", 1, 0.7, -0.3),
                ("chr1", 30, "A", "AT", 3, "Whole_Blood", "ENSG3", "G3", 1, 0.9, 0.5),
                ("chr1", 40, "C", "CA", 4, "Whole_Blood", "ENSG4", "G4", 1, 0.6, 0.2),
            ],
        )
        db.commit()

        vcf = tmp_path / "unnormalized.vcf"
        vcf.write_text(
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=1,length=248956422>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            # Multiallelic padded SNP: CA>TA normalizes to 10 C>T (alt_index=2).
            "1\t10\t.\tCA\tC,TA\t.\tPASS\t.\n"
            # Multiallelic padded deletion: ATG>AG normalizes to 20 AT>A (alt_index=1).
            "1\t20\t.\tATG\tAG,A\t.\tPASS\t.\n"
            # Prefix-padded insertion: 29 CA>CAT normalizes to 30 A>AT.
            "1\t29\t.\tCA\tCAT\t.\tPASS\t.\n"
            # Right-aligned homopolymer insertion: needs FASTA to shift 43 A>AA -> 40 C>CA.
            "1\t43\t.\tA\tAA\t.\tPASS\t.\n",
            encoding="utf-8",
            newline="\n",
        )
        # Without FASTA: parsimonious trimming matches the first three records.
        no_ref_out = tmp_path / "no_ref.tsv"
        metrics = gtex_matches.write_matches(str(vcf), no_ref_out, no_ref_out, db)
        assert metrics["gtex_associations"] == 3
        with no_ref_out.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        assert [
            (r["pos"], r["ref"], r["alt"], r["alt_index"], r["gene_id"]) for r in rows
        ] == [
            ("10", "CA", "TA", "2", "ENSG1"),
            ("20", "ATG", "AG", "1", "ENSG2"),
            ("29", "CA", "CAT", "1", "ENSG3"),
        ]

        # With an indexed FASTA (chr1:40-44 = CAAAA): also left-aligns 43 A>AA -> 40 C>CA.
        fasta = tmp_path / "grch38.fa"
        seq = "N" * 39 + "CAAAAG" + "N" * 55
        fasta.write_text(f">chr1\n{seq}\n", encoding="utf-8", newline="\n")
        run_command(["samtools", "faidx", str(fasta)])
        with_ref_out = tmp_path / "with_ref.tsv"
        metrics = gtex_matches.write_matches(
            str(vcf), with_ref_out, with_ref_out, db, reference=fasta
        )
        assert metrics["gtex_associations"] == 4
        with with_ref_out.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        assert (
            rows[-1]["pos"],
            rows[-1]["ref"],
            rows[-1]["alt"],
            rows[-1]["alt_index"],
            rows[-1]["gene_id"],
        ) == ("43", "A", "AA", "1", "ENSG4")


def _write_gtex_db(db_path: Path, rows: list[tuple[object, ...]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript(
            """
            CREATE TABLE association (
                chrom TEXT, pos INTEGER, ref TEXT, alt TEXT, ordinal INTEGER,
                tissue TEXT, gene TEXT, gene_name TEXT, cs INTEGER, pip REAL, afc REAL,
                PRIMARY KEY (chrom, pos, ref, alt, ordinal)
            ) WITHOUT ROWID;
            PRAGMA user_version=1;
            """
        )
        db.executemany("INSERT INTO association VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        db.commit()
    digest = hashlib.sha256(db_path.read_bytes()).hexdigest()
    gtex_data.receipt_path(db_path).write_text(
        json.dumps({**gtex_data._source(None), "database_sha256": digest}),
        encoding="utf-8",
        newline="\n",
    )


def _write_fasta_dict(fasta: Path, chrom: str, length: int, assembly: str) -> Path:
    dict_path = Path(reference_dict_path(fasta))
    dict_path.write_text(
        f"@HD\tVN:1.6\n@SQ\tSN:{chrom}\tLN:{length}\tAS:{assembly}\n",
        encoding="utf-8",
        newline="\n",
    )
    return dict_path


def test_2639_gtex_preserves_exact_nonminimal_track_keys_without_duplicates(
    tmp_path: Path,
) -> None:
    """#2639: normalization keeps exact-key GTEx matches for nonminimal track
    entries (e.g. chr1_19_CA_CAT_b38) without duplicating shared associations."""
    db_path = tmp_path / "gtex.sqlite"
    _write_gtex_db(
        db_path,
        [
            # Nonminimal track key only: input 19 CA>CAT must still match.
            (
                "chr1",
                19,
                "CA",
                "CAT",
                1,
                "Whole_Blood",
                "ENSG_EXACT",
                "GE",
                1,
                0.9,
                0.5,
            ),
            # Same association stored under both nonminimal and minimal keys.
            ("chr1", 29, "CA", "CAT", 2, "Whole_Blood", "ENSG_DUP", "GD", 1, 0.8, 0.3),
            ("chr1", 30, "A", "AT", 3, "Whole_Blood", "ENSG_DUP", "GD", 1, 0.8, 0.3),
        ],
    )
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t19\t.\tCA\tCAT\t.\tPASS\t.\n"
        "1\t29\t.\tCA\tCAT\t.\tPASS\t.\n",
        encoding="utf-8",
        newline="\n",
    )
    out = tmp_path / "out.tsv"
    with closing(sqlite3.connect(db_path)) as db:
        metrics = gtex_matches.write_matches(str(vcf), out, out, db)
    with out.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    assert metrics["gtex_associations"] == 2
    assert [(r["pos"], r["ref"], r["alt"], r["gene_id"]) for r in rows] == [
        ("19", "CA", "CAT", "ENSG_EXACT"),
        ("29", "CA", "CAT", "ENSG_DUP"),
    ]


def test_2639_grch38_reference_rejects_hg19_fasta_for_hg38_vcf(
    tmp_path: Path,
) -> None:
    """#2639: grch38_reference verifies the FASTA's own build via its index,
    falling back to trimming-only when an explicit hg19 FASTA is supplied for
    an hg38 VCF."""
    lib_dir = tmp_path / "library"
    lib_dir.mkdir()
    _write_gtex_db(
        gtex_data.path(str(lib_dir)),
        [
            ("chr1", 10, "C", "T", 1, "Whole_Blood", "ENSG1", "G1", 1, 0.8, 0.4),
            ("chr1", 40, "C", "CA", 2, "Whole_Blood", "ENSG4", "G4", 1, 0.6, 0.2),
        ],
    )
    vcf = tmp_path / "hg38.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tCA\tC,TA\t.\tPASS\t.\n"
        "chr1\t43\t.\tA\tAA\t.\tPASS\t.\n",
        encoding="utf-8",
        newline="\n",
    )
    seq = "N" * 39 + "CAAAAG" + "N" * 55
    hg19_fa = lib_dir / "hg19.fa"
    hg19_fa.write_text(f">chr1\n{seq}\n", encoding="utf-8", newline="\n")
    run_command(["samtools", "faidx", str(hg19_fa)])
    _write_fasta_dict(hg19_fa, "chr1", len(seq), "GRCh37")

    lib_hg19 = ReferenceLibrary(str(hg19_fa), None, input_path=str(vcf))
    assert lib_hg19.fasta == str(hg19_fa)
    assert lib_hg19.build == "hg38"
    assert grch38_reference(lib_hg19) is None

    out_hg19 = tmp_path / "out_hg19"
    api.annotate.gtex(api.AnnotateGtexParams(input=vcf, ref=hg19_fa, outdir=out_hg19))
    with (out_hg19 / "gtex_eqtl.tsv").open(encoding="utf-8", newline="") as stream:
        hg19_genes = [r["gene_id"] for r in csv.DictReader(stream, delimiter="\t")]
    assert hg19_genes == ["ENSG1"]

    hg38_fa = lib_dir / "grch38.fa"
    hg38_fa.write_text(f">chr1\n{seq}\n", encoding="utf-8", newline="\n")
    run_command(["samtools", "faidx", str(hg38_fa)])
    _write_fasta_dict(hg38_fa, "chr1", len(seq), "GRCh38")

    lib_hg38 = ReferenceLibrary(str(hg38_fa), None, input_path=str(vcf))
    assert grch38_reference(lib_hg38) == str(hg38_fa)

    out_hg38 = tmp_path / "out_hg38"
    api.annotate.gtex(api.AnnotateGtexParams(input=vcf, ref=hg38_fa, outdir=out_hg38))
    with (out_hg38 / "gtex_eqtl.tsv").open(encoding="utf-8", newline="") as stream:
        hg38_genes = [r["gene_id"] for r in csv.DictReader(stream, delimiter="\t")]
    assert hg38_genes == ["ENSG1", "ENSG4"]


def test_2639_gtex_chain_recomputes_without_force_step_on_version_or_index_change(
    tmp_path: Path,
) -> None:
    """#2639: ordinary chain reruns without --force-step recompute stale v1
    sidecars and also recompute when a .gzi index is added to a BGZF FASTA."""
    from wgsextract_cli.core.step_identity import file_identity

    lib_dir = tmp_path / "library"
    lib_dir.mkdir()
    _write_gtex_db(
        gtex_data.path(str(lib_dir)),
        [
            ("chr1", 10, "C", "T", 1, "Whole_Blood", "ENSG1", "G1", 1, 0.8, 0.4),
            ("chr1", 40, "C", "CA", 2, "Whole_Blood", "ENSG4", "G4", 1, 0.6, 0.2),
        ],
    )
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tCA\tC,TA\t.\tPASS\t.\n"
        "chr1\t43\t.\tA\tAA\t.\tPASS\t.\n",
        encoding="utf-8",
        newline="\n",
    )

    # Part A: stale v1 sidecar without FASTA is recomputed without --force-step.
    out_v1 = tmp_path / "out_v1"
    api.annotate.chain(
        api.AnnotateChainParams(
            input=vcf, ref=lib_dir, outdir=out_v1, annotations="gtex"
        )
    )
    sidecar_v1 = out_v1 / "chain_gtex_eqtl.tsv"
    journal_v1 = out_v1 / "chain_annotate.steps.json"
    header_line = sidecar_v1.read_text(encoding="utf-8").splitlines()[0] + "\n"
    sidecar_v1.write_text(header_line, encoding="utf-8", newline="\n")
    doc = json.loads(journal_v1.read_text(encoding="utf-8"))
    doc["steps"]["gtex"]["key"] = "legacy-v1-step-key"
    for item in doc["steps"]["gtex"]["outputs"]:
        if Path(item["path"]).name == sidecar_v1.name:
            item.update(file_identity(sidecar_v1))
    journal_v1.write_text(json.dumps(doc), encoding="utf-8", newline="\n")

    api.annotate.chain(
        api.AnnotateChainParams(
            input=vcf, ref=lib_dir, outdir=out_v1, annotations="gtex"
        )
    )
    with sidecar_v1.open(encoding="utf-8", newline="") as stream:
        assert [r["gene_id"] for r in csv.DictReader(stream, delimiter="\t")] == [
            "ENSG1"
        ]

    # Part B: BGZF GRCh38 FASTA initially has .dict + .fai only (no .gzi);
    # adding .gzi later invalidates reuse on an ordinary rerun without --force-step.
    plain_fa = lib_dir / "grch38.fa"
    seq = "N" * 39 + "CAAAAG" + "N" * 55
    plain_fa.write_text(f">chr1\n{seq}\n", encoding="utf-8", newline="\n")
    run_command(["bgzip", str(plain_fa)])
    bgzf_fa = lib_dir / "grch38.fa.gz"
    run_command(["samtools", "faidx", str(bgzf_fa)])
    _write_fasta_dict(bgzf_fa, "chr1", len(seq), "GRCh38")
    gzi = Path(f"{bgzf_fa}.gzi")
    gzi_bytes = gzi.read_bytes()
    gzi.unlink()

    out_gzi = tmp_path / "out_gzi"
    api.annotate.chain(
        api.AnnotateChainParams(
            input=vcf, ref=bgzf_fa, outdir=out_gzi, annotations="gtex"
        )
    )
    sidecar_gzi = out_gzi / "chain_gtex_eqtl.tsv"
    with sidecar_gzi.open(encoding="utf-8", newline="") as stream:
        assert [r["gene_id"] for r in csv.DictReader(stream, delimiter="\t")] == [
            "ENSG1"
        ]

    # Restore .gzi without modifying the FASTA body or .fai, then rerun normally.
    gzi.write_bytes(gzi_bytes)
    api.annotate.chain(
        api.AnnotateChainParams(
            input=vcf, ref=bgzf_fa, outdir=out_gzi, annotations="gtex"
        )
    )
    with sidecar_gzi.open(encoding="utf-8", newline="") as stream:
        assert [r["gene_id"] for r in csv.DictReader(stream, delimiter="\t")] == [
            "ENSG1",
            "ENSG4",
        ]

    # Part C: plain GRCh38 FASTA initially has .dict only (no .fai); adding .fai
    # later invalidates reuse on an ordinary rerun without --force-step.
    unindexed_fa = lib_dir / "grch38_plain.fa"
    unindexed_fa.write_text(f">chr1\n{seq}\n", encoding="utf-8", newline="\n")
    _write_fasta_dict(unindexed_fa, "chr1", len(seq), "GRCh38")
    out_fai = tmp_path / "out_fai"
    api.annotate.chain(
        api.AnnotateChainParams(
            input=vcf, ref=unindexed_fa, outdir=out_fai, annotations="gtex"
        )
    )
    sidecar_fai = out_fai / "chain_gtex_eqtl.tsv"
    with sidecar_fai.open(encoding="utf-8", newline="") as stream:
        assert [r["gene_id"] for r in csv.DictReader(stream, delimiter="\t")] == [
            "ENSG1"
        ]
    run_command(["samtools", "faidx", str(unindexed_fa)])
    api.annotate.chain(
        api.AnnotateChainParams(
            input=vcf, ref=unindexed_fa, outdir=out_fai, annotations="gtex"
        )
    )
    with sidecar_fai.open(encoding="utf-8", newline="") as stream:
        assert [r["gene_id"] for r in csv.DictReader(stream, delimiter="\t")] == [
            "ENSG1",
            "ENSG4",
        ]


def test_2639_gtex_fasta_reader_respects_online_only_and_read_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2639: GTEx reference left-alignment refuses unapproved online-only
    FASTA/index files and never follows an out-of-scope .gzi symlink."""
    db_path = tmp_path / "gtex.sqlite"
    _write_gtex_db(
        db_path,
        [
            ("chr1", 10, "C", "T", 1, "Whole_Blood", "ENSG1", "G1", 1, 0.8, 0.4),
            ("chr1", 40, "C", "CA", 2, "Whole_Blood", "ENSG4", "G4", 1, 0.6, 0.2),
        ],
    )
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tCA\tC,TA\t.\tPASS\t.\n"
        "chr1\t43\t.\tA\tAA\t.\tPASS\t.\n",
        encoding="utf-8",
        newline="\n",
    )
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    plain_fa = allowed / "ref.fa"
    seq = "N" * 39 + "CAAAAG" + "N" * 55
    plain_fa.write_text(f">chr1\n{seq}\n", encoding="utf-8", newline="\n")
    run_command(["bgzip", str(plain_fa)])
    bgzf_fa = allowed / "ref.fa.gz"
    run_command(["samtools", "faidx", str(bgzf_fa)])
    gzi = Path(f"{bgzf_fa}.gzi")

    # Online-only refusal for FASTA, .fai, and .gzi in server jobs.
    faidx_calls = 0
    real_run_command = gtex_matches.run_command

    def count_faidx(cmd: list[str], *args: object, **kwargs: object) -> object:
        nonlocal faidx_calls
        if len(cmd) > 1 and cmd[1] == "faidx":
            faidx_calls += 1
        return real_run_command(cmd, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gtex_matches, "run_command", count_faidx)
    from wgsextract_cli.core import online_only

    for target in (bgzf_fa, Path(f"{bgzf_fa}.fai"), gzi):
        resolved_target = target.resolve()
        monkeypatch.setattr(
            online_only,
            "is_cloud_offline_path",
            lambda p, expected=resolved_target: Path(p).resolve() == expected,
        )
        out_cloud = tmp_path / f"cloud_{target.name}.tsv"
        with (
            closing(sqlite3.connect(db_path)) as db,
            execution_context.bound(server_job=True),
            pytest.raises(OnlineOnlyError),
        ):
            gtex_matches.write_matches(
                str(vcf), out_cloud, out_cloud, db, reference=bgzf_fa
            )
    assert faidx_calls == 0

    # Out-of-scope .gzi symlink must never be followed or passed to samtools faidx.
    monkeypatch.setattr(online_only, "is_cloud_offline_path", lambda _p: False)
    outside_gzi = outside / "secret.gzi"
    gzi.replace(outside_gzi)
    try:
        gzi.symlink_to(outside_gzi)
    except OSError as error:
        pytest.skip(f"Symlinks are unavailable: {error}")

    out_scope = tmp_path / "scoped.tsv"
    with (
        closing(sqlite3.connect(db_path)) as db,
        read_scope.limited_to_folders([allowed]),
    ):
        metrics = gtex_matches.write_matches(
            str(vcf), out_scope, out_scope, db, reference=bgzf_fa
        )
    assert faidx_calls == 0
    assert metrics["gtex_associations"] == 1
    with out_scope.open(encoding="utf-8", newline="") as stream:
        assert [r["gene_id"] for r in csv.DictReader(stream, delimiter="\t")] == [
            "ENSG1"
        ]


def test_2639_gtex_compressed_cache_shares_forward_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2639: sorted indels beyond 65,536 bp share the compressed FASTA
    forward-lookahead cache window instead of spawning faidx per site."""
    bases = ["G"] * 75_000
    sites = [66_010, 66_110, 66_510, 68_010]
    for pos in sites:
        # 1-based pos..pos+4 = CAAAA so right-aligned (pos+3) A>AA shifts to pos C>CA.
        bases[pos - 1 : pos + 4] = list("CAAAA")
    plain_fa = tmp_path / "long.fa"
    seq = "".join(bases)
    lines = [">chr1\n", *(seq[i : i + 80] + "\n" for i in range(0, len(seq), 80))]
    plain_fa.write_text("".join(lines), encoding="utf-8", newline="\n")
    run_command(["bgzip", str(plain_fa)])
    bgzf_fa = tmp_path / "long.fa.gz"
    run_command(["samtools", "faidx", str(bgzf_fa)])

    db_path = tmp_path / "gtex.sqlite"
    _write_gtex_db(
        db_path,
        [
            (
                "chr1",
                pos,
                "C",
                "CA",
                idx,
                "Whole_Blood",
                f"ENSG{idx}",
                f"G{idx}",
                1,
                0.8,
                0.2,
            )
            for idx, pos in enumerate(sites, start=1)
        ],
    )
    vcf = tmp_path / "sorted_indels.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(f"chr1\t{pos + 3}\t.\tA\tAA\t.\tPASS\t.\n" for pos in sites),
        encoding="utf-8",
        newline="\n",
    )

    faidx_calls = 0
    real_run_command = gtex_matches.run_command

    def count_faidx(cmd: list[str], *args: object, **kwargs: object) -> object:
        nonlocal faidx_calls
        if len(cmd) > 1 and cmd[1] == "faidx":
            faidx_calls += 1
        return real_run_command(cmd, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gtex_matches, "run_command", count_faidx)
    out = tmp_path / "out.tsv"
    with closing(sqlite3.connect(db_path)) as db:
        metrics = gtex_matches.write_matches(str(vcf), out, out, db, reference=bgzf_fa)
    assert metrics["gtex_associations"] == len(sites)
    assert faidx_calls == 1


def test_2606_resolver_honors_patched_gtex_data_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patching gtex_data.installed still intercepts ReferenceLibrary.gtex_file."""
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    called: list[Path] = []

    def fake_installed(table: Path, **_kwargs: object) -> bool:
        called.append(table)
        return True

    monkeypatch.setattr(gtex_data, "installed", fake_installed)
    lib = ReferenceLibrary(str(tmp_path))
    assert lib.gtex_file == str(gtex_data.path(str(tmp_path)))
    assert called == [gtex_data.path(str(tmp_path))]
