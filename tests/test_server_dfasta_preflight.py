"""Server preflight readiness tests for diploid consensus FASTA (.dfna) inputs."""

from __future__ import annotations

import gzip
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
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _patch_cloud_stats,
)
from tests.test_server_contracts import validate
from wgsextract_cli.core import execution_context
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
from wgsextract_cli.core.raw.reader import DiploidFastaReader
from wgsextract_cli.core.utils import run_command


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
) -> Path:
    header = (
        f">{chrom} [name={sample}] [reference={reference}] [LN={len(seq)}]"
        f" [format=wgse-diploid-fasta/1.0]\n{seq}\n"
    )
    path.write_text(header, encoding="utf-8")
    if make_fai:
        offset = len(header.splitlines(keepends=True)[0].encode("utf-8"))
        Path(f"{path}.fai").write_text(
            f"{chrom}\t{len(seq)}\t{offset}\t{len(seq)}\t{len(seq) + 1}\n",
            encoding="utf-8",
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


@pytest.mark.parametrize("source_online_only", [False, True], ids=["local", "cloud"])
def test_dfasta_header_tag_discloses_index_without_dfna_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_online_only: bool
) -> None:
    source = _write_plain_dfna(tmp_path / "consensus.txt")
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
        assert (status, refused["error"]["code"]) == (409, "file_online_only")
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
