"""Server preflight readiness tests for diploid consensus FASTA (.dfna) inputs."""

from __future__ import annotations

import contextlib
import gzip
import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.consent_disclosure import record_consent_access
from tests.consent_worker import read_worker_access
from tests.htslib_helpers import needs_tools, write_fasta
from tests.server_fast_runtime import (
    install_fast_server_workers,
    recorded_worker_command,
)
from tests.server_helpers import _serve
from tests.test_lineage_haplogroups import _haplogrep as fake_haplogrep
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _patch_cloud_stats,
)
from tests.test_server_contracts import validate
from wgsextract_cli.commands.ancestry._dfasta_relate import resolve_relate_reference
from wgsextract_cli.core import execution_context
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.raw._io import iter_reference_fasta
from wgsextract_cli.core.raw.dfasta_evidence import extract_dfasta_region_vcf
from wgsextract_cli.core.raw.reader import DiploidFastaReader
from wgsextract_cli.core.ref_library.assets import MAX_INDEX_BYTES
from wgsextract_cli.core.ref_library.mitochondrial import RCRS_MD5, pinned_sequences
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.job_paths import online_only_input_paths
from wgsextract_cli.server.operations import PathGuard, find, params_from_json


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    yield


def _write_plain_dfna(
    path: Path,
    *,
    chrom: str = "chr1",
    seq: str = "ACGTACGTAC",
    reference: str = "GRCh38",
    sample: str = "S1",
    make_fai: bool = True,
    ref_md5: str | None = None,
) -> Path:
    header = (
        f">{chrom} [name={sample}] [reference={reference}] [LN={len(seq)}]"
        " [format=wgse-diploid-fasta/1.0]"
        + (f" [M5={ref_md5}]" if ref_md5 else "")
        + f"\n{seq}\n"
    )
    # The .fai offsets below count LF bytes, even on Windows.
    path.write_text(header, encoding="utf-8", newline="\n")
    if make_fai:
        offset = len(header.splitlines(keepends=True)[0].encode("utf-8"))
        Path(f"{path}.fai").write_text(
            f"{chrom}\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n",
            encoding="utf-8",
            newline="\n",
        )
    return path


def test_dfasta_preflight_ready_and_missing_index_warns(tmp_path: Path) -> None:
    indexed = _write_plain_dfna(tmp_path / "indexed.dfna", make_fai=True)
    unindexed = _write_plain_dfna(tmp_path / "unindexed.dfna", make_fai=False)
    broken = tmp_path / "broken.dfna"
    broken.write_text("not a fasta header\nACGT\n", encoding="utf-8")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(indexed)}},
        )
        assert status == 200 and report["ready"], report
        validate(report, "Estimate")
        assert report["diagnostics"] == []

        # Missing .fai warns (sequential fallback), does not block.
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(unindexed)}},
        )
        assert status == 200 and report["ready"], report
        codes = {item["code"]: item["severity"] for item in report["diagnostics"]}
        assert codes.get("index_missing") == "warning"

        # Unreadable header blocks with dfasta_header_unreadable.
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(broken)}},
        )
        assert status == 200 and not report["ready"], report
        codes = {item["code"]: item["severity"] for item in report["diagnostics"]}
        assert codes.get("dfasta_header_unreadable") == "error"


def test_dfasta_preflight_stale_index_and_plain_gzip(tmp_path: Path) -> None:
    stale = _write_plain_dfna(tmp_path / "stale.dfna", make_fai=True)
    fai = Path(f"{stale}.fai")
    now = stale.stat().st_mtime
    os.utime(fai, (now - 120, now - 120))

    plain_gz = tmp_path / "plain.dfna.gz"
    with gzip.open(plain_gz, "wt", encoding="utf-8") as stream:
        stream.write(">chr1 [name=S1] [reference=GRCh38] [LN=8]\nACGTACGT\n")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(stale)}},
        )
        assert status == 200 and report["ready"], report
        assert any(
            item["code"] == "index_stale" and item["severity"] == "warning"
            for item in report["diagnostics"]
        )

        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(plain_gz)}},
        )
        assert status == 200 and report["ready"], report
        assert any(
            item["code"] == "dfasta_not_bgzf" and item["severity"] == "warning"
            for item in report["diagnostics"]
        )


def test_dfasta_preflight_build_mismatch_compare_and_phase(tmp_path: Path) -> None:
    hg38_a = _write_plain_dfna(tmp_path / "child_38.dfna", reference="GRCh38")
    hg38_b = _write_plain_dfna(tmp_path / "mom_38.dfna", reference="GRCh38")
    hg19_b = _write_plain_dfna(tmp_path / "other_19.dfna", reference="GRCh37")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, ok_cmp = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/compare",
                "params": {"input": str(hg38_a), "input2": str(hg38_b)},
            },
        )
        assert status == 200 and ok_cmp["ready"], ok_cmp

        status, bad_cmp = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/compare",
                "params": {"input": str(hg38_a), "input2": str(hg19_b)},
            },
        )
        assert status == 200 and not bad_cmp["ready"], bad_cmp
        assert any(
            item["code"] == "assembly_mismatch" and item["severity"] == "error"
            for item in bad_cmp["diagnostics"]
        )

        status, ok_phase = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/phase",
                "params": {"input": str(hg38_a), "mother": str(hg38_b)},
            },
        )
        assert status == 200 and ok_phase["ready"], ok_phase

        status, bad_phase = client.request(
            "POST",
            "/estimate",
            {
                "op": "raw/phase",
                "params": {"input": str(hg38_a), "mother": str(hg19_b)},
            },
        )
        assert status == 200 and not bad_phase["ready"], bad_phase
        assert any(
            item["code"] == "assembly_mismatch" and item["severity"] == "error"
            for item in bad_phase["diagnostics"]
        )


def test_dfasta_preflight_microarray_no_ref_and_relate_pair(tmp_path: Path) -> None:
    s1 = _write_plain_dfna(tmp_path / "s1.dfna", reference="GRCh38", sample="S1")
    s2 = _write_plain_dfna(tmp_path / "s2.dfna", reference="GRCh38", sample="S2")

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Microarray export from dFASTA should not require a reference FASTA.
        status, micro = client.request(
            "POST",
            "/estimate",
            {
                "op": "microarray",
                "params": {"input": str(s1), "formats": "combined_v5"},
            },
        )
        assert status == 200, micro
        assert not any(
            item["code"] == "reference_unconfirmed" for item in micro["diagnostics"]
        ), micro

        # Relatedness pair check accepts two dFASTA files.
        status, relate = client.request(
            "POST",
            "/estimate",
            {
                "op": "ancestry/relate",
                "params": {
                    "inputs": [str(s1), str(s2)],
                    "require_pair": True,
                },
            },
        )
        assert status == 200 and relate["ready"], relate
        assert not any(
            item["code"] == "relatedness_needs_pair" for item in relate["diagnostics"]
        )

        # Single dFASTA triggers relatedness_needs_pair when require_pair is set.
        status, relate_one = client.request(
            "POST",
            "/estimate",
            {
                "op": "ancestry/relate",
                "params": {
                    "inputs": [str(s1)],
                    "require_pair": True,
                },
            },
        )
        assert status == 200 and not relate_one["ready"], relate_one
        assert any(
            item["code"] == "relatedness_needs_pair"
            for item in relate_one["diagnostics"]
        )


@pytest.mark.parametrize("filename", ["consensus.txt", "consensus.vcf"])
@pytest.mark.parametrize("source_online_only", [False, True], ids=["local", "cloud"])
def test_dfasta_header_tag_discloses_index_without_dfna_suffix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_online_only: bool,
    filename: str,
) -> None:
    source = _write_plain_dfna(tmp_path / filename)
    fai = Path(f"{source}.fai")
    placeholders = (source, fai) if source_online_only else (fai,)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=placeholders)
    params = {"input": str(source)}
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(path.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
                for path in placeholders
            },
        )
        route = "/ops/raw/info"
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        assert refused["error"]["code"] == "file_online_only"
        review = refused["online_only"]
        disclosed = {source.parent / name for name in review["files"]}
        assert disclosed == set(placeholders)
        assert not trace.exists()

        status, done = client.request(
            "POST",
            f"{route}?wait=15&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
        access = read_worker_access(trace)
        access.assert_disclosed(paths=disclosed)
        assert access.opened_paths == {path.resolve() for path in placeholders}


@pytest.mark.parametrize(
    ("op", "options", "offline_file", "input_name"),
    [
        ("raw/info", {"verify_md5": True}, "hg38.fa", "sample.dfna"),
        ("consensus/to-gvcf", {}, "hg38.fa", "sample.dfna"),
        ("microarray", {"formats": "combined_v5"}, "hg38.fa.fai", "sample.dfna"),
        ("microarray", {"formats": "combined_v5"}, "hg38.fa.fai", "sample.txt"),
        ("lineage/y-private", {}, "hg38.fa", "sample.dfna"),
    ],
)
def test_dfasta_discloses_header_selected_library_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    options: dict[str, str | bool],
    offline_file: str,
    input_name: str,
) -> None:
    source = _write_plain_dfna(
        tmp_path / input_name,
        reference="hg38",
        ref_md5="45aff2fecf7615d56bc0567dffab9fa8",
    )
    library = tmp_path / "ref"
    library.mkdir()
    (library / "first.fa").write_text(">chr1\nAAAAAAAAAA\n", encoding="utf-8")
    (library / "hg38.fa").write_bytes(b">chr1\nACGTACGTAC\n")
    (library / "hg38.fa.fai").write_bytes(b"chr1\t10\t6\t10\t11\n")
    placeholder = library / offline_file
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=(placeholder,))
    route = f"/ops/{op}"
    params = {"input": str(source), "ref": str(library), **options}

    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(placeholder.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
            },
        )
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        assert refused["error"]["code"] == "file_online_only"
        assert refused["online_only"]["files"] == [offline_file]
        assert not trace.exists()

        if op == "raw/info":
            digest = refused["online_only"]["digest"]
            status, done = client.request(
                "POST",
                f"{route}?wait=15&allow_online_only=1&online_only_digest={digest}",
                params,
            )
            assert status == 200 and done["status"] == "succeeded", done
            access = read_worker_access(trace)
            access.assert_disclosed(paths=(placeholder,))
            assert access.opened_paths == {placeholder.resolve()}


def test_microarray_keeps_vcf_precedence_over_dfasta_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "consensus.vcf")
    fai = Path(f"{source}.fai")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(fai.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    values = {"input": str(source), "formats": "combined_v5"}
    op = find("microarray")
    assert (
        online_only_input_paths(
            op.name, params_from_json(op, values), values, PathGuard([str(tmp_path)])
        )
        == ()
    )


def test_relate_discloses_reference_for_each_dfasta_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "ref"
    library.mkdir()
    refs = (library / "first.fa", library / "second.fa")
    for ref in refs:
        ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    inputs = [
        _write_plain_dfna(tmp_path / f"sample{i}.dfna", reference=ref.stem)
        for i, ref in enumerate(refs)
    ]
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(ref.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for ref in refs
        },
    )
    route = "/ops/ancestry/relate"
    params = {"inputs": list(map(str, inputs)), "ref": str(library)}
    with _serve(tmp_path, [tmp_path], network="off") as client:
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
    assert status == 409, refused
    assert set(refused["online_only"]["files"]) == {ref.name for ref in refs}


@needs_tools("samtools")
def test_relate_does_not_decompress_unapproved_dfasta_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = tmp_path / "hg38.fa.gz"
    with gzip.open(ref, "wt", encoding="utf-8") as stream:
        stream.write(">chr1\nACGTACGTAC\n")
    source = _write_plain_dfna(tmp_path / "sample.dfna", reference="hg38")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(ref.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    with (
        contextlib.ExitStack() as stack,
        execution_context.bound(server_job=True),
        record_consent_access() as access,
    ):
        with pytest.raises(OnlineOnlyError, match=ref.name):
            resolve_relate_reference(
                str(source), "dfasta", ref, str(tmp_path), stack, {}
            )
    access.assert_disclosed()


def test_cloud_dfasta_and_header_selected_reference_complete_after_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "ref"
    library.mkdir()
    other = library / "first.fa"
    other.write_text(">chr1\nAAAAAAAAAA\n", encoding="utf-8")
    ref = library / "hg38.fa"
    ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    source = _write_plain_dfna(
        tmp_path / "sample.dfna",
        reference=ref.stem,
        ref_md5="45aff2fecf7615d56bc0567dffab9fa8",
    )
    placeholders = (source, ref)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=placeholders)
    route = "/ops/raw/info"
    params = {"input": str(source), "ref": str(library), "verify_md5": True}
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(p.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
                for p in placeholders
            },
        )
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        review = refused["online_only"]
        assert set(review["files"]) == {path.name for path in placeholders}
        assert review["references"] == [source.name]
        assert not trace.exists()
        status, done = client.request(
            "POST",
            f"{route}?wait=15&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
    assert read_worker_access(trace).opened_paths == {
        path.resolve() for path in placeholders
    }


def test_microarray_discloses_reference_candidates_without_reading_cloud_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "consensus.txt", reference="hg38")
    library = tmp_path / "ref"
    library.mkdir()
    ref = library / "hg38.fa"
    ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(p.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for p in (source, ref)
        },
    )
    route = "/ops/microarray"
    params = {"input": str(source), "ref": str(library), "formats": "combined_v5"}
    with _serve(tmp_path, [tmp_path], network="off") as client:
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
    assert status == 409, refused
    assert set(refused["online_only"]["files"]) == {source.name, ref.name}
    assert refused["online_only"]["references"] == [source.name]


@pytest.mark.parametrize("name", ["raw/info", "raw/compare"])
def test_raw_info_and_compare_do_not_disclose_vcf_assets_for_cloud_dfasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    source = _write_plain_dfna(tmp_path / "consensus.vcf")
    other = _write_plain_dfna(tmp_path / "other.dfna")
    vcsi = Path(f"{source}.csi")
    vcsi.touch()
    ref = tmp_path / "hg38.fa"
    ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(p.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
            for p in (source, ref, vcsi)
        },
    )
    values = {"input": str(source)}
    if name == "raw/info":
        values["ref"] = str(tmp_path)
    else:
        values["input2"] = str(other)
    op = find(name)
    assert online_only_input_paths(
        name, params_from_json(op, values), values, PathGuard([str(tmp_path)])
    ) == (source,)


def test_extract_region_discloses_library_reference_for_dfasta_vcf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "sample.dfna")
    library = tmp_path / "ref"
    library.mkdir()
    ref = library / "hg38.fa"
    ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(ref.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    values = {
        "input": str(source),
        "ref": str(library),
        "target": "autox",
        "formats": "vcf",
    }
    op = find("extract/region")
    assert online_only_input_paths(
        op.name, params_from_json(op, values), values, PathGuard([str(tmp_path)])
    ) == (ref,)


def test_extract_dfasta_region_does_not_index_unapproved_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "sample.dfna")
    ref = tmp_path / "hg38.fa"
    ref.write_text(">chr1\nACGTACGTAC\n", encoding="utf-8")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(ref.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    with execution_context.bound(server_job=True), record_consent_access() as access:
        with pytest.raises(OnlineOnlyError, match=ref.name):
            extract_dfasta_region_vcf(source, ref, ["chr1"], tmp_path / "region.vcf.gz")
    access.assert_disclosed()


def test_dfasta_online_only_header_is_not_opened_on_approval_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "sample.dfna", reference="hg38")
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(source.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    route = "/ops/raw/info?allow_online_only=1&online_only_digest=stale"
    params = {"input": str(source), "ref": str(tmp_path), "verify_md5": True}
    with _serve(tmp_path, [tmp_path], network="off") as client:
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        assert refused["online_only"]["files"] == [source.name]
        assert refused["online_only"]["references"] == [source.name]


@pytest.mark.parametrize(
    ("ref_online_only", "large_library"),
    [
        pytest.param(False, False, id="local"),
        pytest.param(True, False, id="cloud"),
        pytest.param(True, True, id="2580-cloud-large-library"),
    ],
)
def test_dfasta_reference_probe_limit_requires_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ref_online_only: bool,
    large_library: bool,
) -> None:
    source = _write_plain_dfna(
        tmp_path / "sample.dfna",
        reference="hg38",
        ref_md5="45aff2fecf7615d56bc0567dffab9fa8",
    )
    library = tmp_path / "ref"
    library.mkdir()
    ref = library / "hg38.fa"
    ref.write_bytes(b">chr1\nACGTACGTAC\n")
    fai = library / "hg38.fa.fai"
    with fai.open("wb") as index:
        index.write(b"chr1\t10\t6\t10\t11\n")
        index.truncate(MAX_INDEX_BYTES + 1)
    if large_library:
        for entry in range(257):
            (library / f"unrelated-{entry}.txt").touch()

    placeholders = (ref,) if ref_online_only else ()
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=placeholders)
    route = "/ops/raw/info"
    params = {"input": str(source), "ref": str(library), "verify_md5": True}
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(path.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
                for path in placeholders
            },
        )
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        review = refused["online_only"]
        assert review["files"] == [path.name for path in placeholders]
        assert review["references"] == [fai.name]
        assert refused["error"]["code"] == (
            "file_online_only" if ref_online_only else "reference_unconfirmed"
        )
        assert not trace.exists()

        status, done = client.request(
            "POST",
            f"{route}?wait=15&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
    assert read_worker_access(trace).opened_paths == {
        path.resolve() for path in placeholders
    }


@needs_tools("bcftools", "bgzip", "samtools", "tabix")
@pytest.mark.parametrize("bgzf", [False, True], ids=["plain", "bgzf"])
def test_extract_region_discloses_indexed_reference_despite_oversized_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bgzf: bool
) -> None:
    source = _write_plain_dfna(tmp_path / "sample.dfna", seq="TCGTACGTAC")
    library = tmp_path / "library"
    library.mkdir()
    for entry in range(257):
        (library / f"unrelated-{entry}.txt").touch()
    ref = tmp_path / "selected.fa"
    decoy = tmp_path / "alternate.fa"
    decoy.write_bytes(b">chr1\nGGGGGGGGGG\n")
    plain = b">chr1\nACGTACGTAC\n"
    if bgzf:
        uncompressed = tmp_path / "uncompressed.txt"
        uncompressed.write_bytes(plain)
        with ref.open("wb") as stream:
            run_command(["bgzip", "-c", str(uncompressed)], stdout=stream)
    else:
        ref.write_bytes(plain)
    run_command(["samtools", "faidx", str(ref)])
    fai, gzi = Path(f"{ref}.fai"), Path(f"{ref}.gzi")
    if not bgzf:
        # An unused sidecar is online-only both at admission and in the worker.
        gzi.touch()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({"files": {"ref": ref.name}}).ljust(MAX_INDEX_BYTES + 1),
        encoding="utf-8",
    )
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[fai, gzi])
    route = "/ops/extract/region?wait=15"
    params = {
        "input": str(source),
        "ref": str(library),
        "target": "autox",
        "formats": "vcf",
        "outdir": str(tmp_path),
    }
    cloud = (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        with monkeypatch.context() as first:
            placeholders = [fai] if bgzf else [fai, gzi]
            _patch_cloud_stats(
                first, {_cloud_stat_key(path.stat()): cloud for path in placeholders}
            )
            with record_consent_access() as access:
                status, refused = client.request("POST", route, params)
            access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert status == 409, refused
        review = refused["online_only"]
        assert review["files"] == [fai.name]
        assert review["references"] == [manifest.name]
        assert not trace.exists()

        _patch_cloud_stats(
            monkeypatch, {_cloud_stat_key(path.stat()): cloud for path in (fai, gzi)}
        )
        approved_route = f"{route}&allow_online_only=1&online_only_digest="
        if bgzf:
            status, refused = client.request(
                "POST", approved_route + review["digest"], params
            )
            assert status == 409, refused
            fresh = refused["online_only"]
            assert fresh["digest"] != review["digest"]
            assert set(fresh["files"]) == {fai.name, gzi.name}
            assert fresh["references"] == [manifest.name]
            assert not trace.exists()
            review = fresh
        status, done = client.request("POST", approved_route + review["digest"], params)
        assert status == 200 and done["status"] == "succeeded", done

    read_worker_access(trace).assert_disclosed(paths=[fai, gzi] if bgzf else [fai])
    # Query the indexed output; the alternate reference would call other alleles.
    output = tmp_path / "sample_autosomes_X.vcf.gz"
    calls = run_command(
        ["bcftools", "query", "-r", "chr1:1-1", "-f", "%REF\t%ALT\n", str(output)],
        capture_output=True,
    )
    assert calls.stdout.strip() == "A\tT"


def test_raw_info_ignores_online_only_gzi_for_plain_dfasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _write_plain_dfna(tmp_path / "sample.dfna")
    gzi = Path(f"{source}.gzi")
    gzi.touch()
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=[gzi])
    _patch_cloud_stats(
        monkeypatch,
        {_cloud_stat_key(gzi.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
    )
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, done = client.request(
            "POST", "/ops/raw/info?wait=15", {"input": str(source)}
        )
    assert status == 200 and done["status"] == "succeeded", done
    read_worker_access(trace).assert_disclosed()


def test_dfasta_reference_body_that_becomes_online_only_is_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = _write_plain_dfna(tmp_path / "hg38.fa")
    with DiploidFastaReader(ref, reference=True) as reader:
        _patch_cloud_stats(
            monkeypatch,
            {_cloud_stat_key(ref.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
        )
        entry = reader.main_contigs["chr1"]
        with (
            execution_context.bound(server_job=True),
            record_consent_access() as access,
        ):
            with pytest.raises(OnlineOnlyError, match=ref.name):
                next(iter_reference_fasta(str(ref)))
            with pytest.raises(OnlineOnlyError, match=ref.name):
                DiploidFastaReader(ref, reference=True)
            with pytest.raises(OnlineOnlyError, match=ref.name):
                reader.fetch_raw_slice(entry, 0, 1)
        access.assert_disclosed()


@needs_tools("bgzip", "samtools")
@pytest.mark.parametrize("filename", ["sample.dfna.gz", "sample.dfna", "sample.fa"])
def test_dfasta_bgzf_indexes_are_disclosed_before_worker_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    plain = _write_plain_dfna(tmp_path / "source.dfna", make_fai=False)
    run_command(["bgzip", str(plain)])
    bgz = tmp_path / filename
    Path(f"{plain}.gz").rename(bgz)
    run_command(["samtools", "faidx", str(bgz)])
    fai, gzi = Path(f"{bgz}.fai"), Path(f"{bgz}.gzi")
    indexes = (fai, gzi)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(trace, online_only=indexes)
    params = {"input": str(bgz)}

    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        status, report = client.request(
            "POST", "/estimate", {"op": "raw/info", "params": params}
        )
        assert status == 200 and report["ready"], report
        assert report["diagnostics"] == []

        _patch_cloud_stats(
            monkeypatch,
            {
                _cloud_stat_key(path.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
                for path in indexes
            },
        )
        route = "/ops/raw/info"
        with record_consent_access() as access:
            status, refused = client.request("POST", route, params)
        access.assert_disclosed(urls=[f"{client.url}{route}"])
        assert (status, refused["error"]["code"]) == (409, "file_online_only")
        review = refused["online_only"]
        disclosed = {bgz.parent / name for name in review["files"]}
        assert disclosed == set(indexes)
        assert not trace.exists()

        status, done = client.request(
            "POST",
            "/ops/raw/info?wait=15&allow_online_only=1"
            f"&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
        access = read_worker_access(trace)
        access.assert_disclosed(paths=disclosed)
        assert access.opened_paths == {path.resolve() for path in indexes}

    # A worker may see an index become online-only after admission.
    for approved, refused_index in (((), fai), ((fai,), gzi)):
        with (
            execution_context.bound(
                server_job=True,
                approved_online_only=frozenset(
                    map(execution_context.online_only_key, approved)
                ),
            ),
            record_consent_access() as access,
            pytest.raises(OnlineOnlyError) as error,
        ):
            DiploidFastaReader(bgz)
        assert refused_index.name in str(error.value)
        access.assert_disclosed(paths=approved)


@needs_tools("bcftools", "bgzip", "samtools")
@pytest.mark.parametrize(
    "name", ["reference.fa", "reference"], ids=["fa", "suffixless"]
)
def test_lineage_mt_dfasta_discloses_explicit_bgzf_reference_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    rcrs, _ = pinned_sequences()
    source = _write_plain_dfna(
        tmp_path / "sample.dfna", chrom="chrM", seq=rcrs, ref_md5=RCRS_MD5
    )
    plain = tmp_path / "rcrs.fa"
    plain.write_text(f">chrM\n{rcrs}\n", encoding="utf-8", newline="\n")
    ref = tmp_path / name
    with ref.open("wb") as stream:
        run_command(["bgzip", "-c", str(plain)], stdout=stream)
    run_command(["samtools", "faidx", str(ref)])
    gzi = Path(f"{ref}.gzi")

    with get_config_path().open("a", encoding="utf-8") as config:
        config.write(f"haplogrep_executable = {json.dumps(fake_haplogrep(tmp_path))}\n")
    reload_settings()
    trace = tmp_path / "consent-access.json"
    # The Python classifier needs no installed tree and uses native paths,
    # even when cloud-stat simulation selects Windows path conversion.
    worker = recorded_worker_command(
        trace,
        "from wgsextract_cli.commands import lineage\n"
        "from wgsextract_cli.core.haplogrep_trees import tree_location\n"
        "lineage.ensure_tree = tree_location\n"
        "lineage.java_local_path = str\n",
        online_only=[gzi],
    )
    route = "/ops/lineage/mt?wait=15"
    params = {"input": str(source), "ref": str(ref)}
    with _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client:
        # If the index becomes online-only after admission, the worker refuses it.
        status, done = client.request("POST", route, params)
        assert status == 200 and done["status"] == "failed", done
        assert gzi.name in done["result"]["error"]["message"]
        read_worker_access(trace).assert_disclosed()
        trace.unlink()

        _patch_cloud_stats(
            monkeypatch,
            {_cloud_stat_key(gzi.stat()): (FILE_ATTRIBUTE_OFFLINE, _CLOUD_REPARSE_TAG)},
        )
        status, refused = client.request("POST", route, params)
        assert (status, refused.get("error", {}).get("code")) == (
            409,
            "file_online_only",
        ), refused
        review = refused["online_only"]
        assert review["files"] == [gzi.name]
        assert not trace.exists()

        status, done = client.request(
            "POST",
            f"{route}&allow_online_only=1&online_only_digest={review['digest']}",
            params,
        )
        assert status == 200 and done["status"] == "succeeded", done
    read_worker_access(trace).assert_disclosed(paths=[gzi])


def test_dfasta_preflight_corrupt_gz_reports_unreadable_header(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.dfna.gz"
    # Valid gzip magic header followed by corrupt DEFLATE stream bytes -> zlib.error.
    corrupt.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff\xff\xff\x00\x00")
    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {"op": "raw/info", "params": {"input": str(corrupt)}},
        )
        assert status == 200 and not report["ready"], report
        assert any(
            item["code"] == "dfasta_header_unreadable" and item["severity"] == "error"
            for item in report["diagnostics"]
        ), report


@needs_tools("samtools")
def test_dfasta_preflight_selects_matching_header_reference_from_library(
    tmp_path: Path,
) -> None:
    # Put a wrong-build FASTA first alphabetically so naive default selection mismatches.
    write_fasta(tmp_path / "first.fa", {"chr1": "A" * 100}, assembly="GRCh37")
    write_fasta(tmp_path / "second.fa", {"chr1": "A" * 100}, assembly="CHM13v2.0")
    source = tmp_path / "sample.dfna"
    seq = "A" * 100
    header = f">chr1 [name=S1] [reference=second] [LN={len(seq)}]\n{seq}\n"
    source.write_text(header, encoding="utf-8")
    offset = len(header.splitlines(keepends=True)[0].encode("utf-8"))
    Path(f"{source}.fai").write_text(
        f"chr1\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n",
        encoding="utf-8",
    )

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for op, extra in (
            ("consensus/to-gvcf", {}),
            ("raw/info", {"verify_md5": True}),
        ):
            status, report = client.request(
                "POST",
                "/estimate",
                {
                    "op": op,
                    "params": {"input": str(source), "ref": str(tmp_path), **extra},
                },
            )
            assert status == 200 and report["ready"], (op, report)
            assert not any(
                item["code"] == "assembly_mismatch" for item in report["diagnostics"]
            ), (op, report)
