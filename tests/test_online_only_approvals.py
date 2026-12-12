"""An approved job reads only the online-only files its admission disclosed (#2274, #2351)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.consent_disclosure import record_consent_access
from tests.consent_worker import read_worker_access, recorded_worker
from tests.fake_tool_launchers import python_tool
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.server_helpers import _serve
from tests.test_online_only_files import (
    _CLOUD_REPARSE_TAG,
    _cloud_stat_key,
    _forbid_reads,
    _patch_cloud_stats,
)
from tests.test_online_only_files_jobs import _write_bam_with_m5
from tests.test_online_only_files_remaining import _write_download_manifest
from wgsextract_cli import api
from wgsextract_cli.api import QcVcfParams
from wgsextract_cli.core import (
    ancestry_reference,
    execution_context,
    gene_map,
    gene_models,
    haplogrep_trees,
    online_only,
    pgs_reference,
    vcf_reference,
)
from wgsextract_cli.core.config import scoped_config, settings
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.microarray import targets, templates
from wgsextract_cli.core.microarray.ref_bases import find_local_fasta_for_build
from wgsextract_cli.core.paths import (
    FILE_ATTRIBUTE_OFFLINE,
    FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
)
from wgsextract_cli.core.ref_library import download_manifest
from wgsextract_cli.core.ref_library.assets import (
    refuse_unapproved_online_only_reference,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import UsageError, run_command
from wgsextract_cli.server import worker as server_worker
from wgsextract_cli.server.job_record import Job, save_record
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import PathGuard, RequestError, find
from wgsextract_cli.server.preflight import estimate
from wgsextract_cli.server.reference_probe import y_mt_reference

_HG38_CHR1 = 248_956_422
_HG19_CHR1 = 249_250_621


def _offline(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    _patch_cloud_stats(
        monkeypatch,
        {
            _cloud_stat_key(path.stat()): (
                FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                _CLOUD_REPARSE_TAG,
            )
            for path in paths
        },
    )


@pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="os.open needs dir_fd")
def test_record_consent_access_records_dir_fd_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "inputs"
    directory.mkdir()
    placeholder = directory / "sample.txt"
    placeholder.write_bytes(b"sample")
    unrelated = tmp_path / placeholder.name
    unrelated.write_bytes(b"unrelated")
    _offline(monkeypatch, placeholder, unrelated)
    monkeypatch.chdir(tmp_path)

    empty = directory / "empty"
    empty.mkdir()
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with record_consent_access(deletion_roots=[directory]) as access:
            fd = os.open(os.fsencode(placeholder.name), os.O_RDONLY, dir_fd=dir_fd)
            with os.fdopen(fd, "rb") as stream:
                assert stream.read() == b"sample"
            os.unlink(os.fsencode(placeholder.name), dir_fd=dir_fd)
            os.rmdir(empty)
            unrelated.unlink()  # Not part of the selected deletion scope.
    finally:
        os.close(dir_fd)

    assert access.opened_paths == {placeholder.resolve()}
    assert access.deleted_paths == {placeholder.resolve(), empty.resolve()}
    with pytest.raises(AssertionError, match="paths=.*sample.txt"):
        access.assert_disclosed(deletions=[placeholder, empty])
    with pytest.raises(AssertionError, match="deletions=.*sample.txt"):
        access.assert_disclosed(paths=[placeholder], deletions=[empty])


def _fasta(folder: Path, name: str, chr1: int) -> Path:
    fasta = folder / name
    fasta.write_text(">chr1\n" + "A" * 50 + "\n", encoding="utf-8")
    Path(f"{fasta}.fai").write_text(f"chr1\t{chr1}\t6\t50\t51\n", encoding="utf-8")
    return fasta


def _use_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reflib: Path) -> None:
    """The reference library for admission (these settings) and the worker
    (its config.toml)."""
    monkeypatch.setitem(settings, "reference_library", str(reflib))
    (tmp_path / "config.toml").write_text(
        f"reference_library = {json.dumps(str(reflib))}\n", encoding="utf-8"
    )


def run_approved_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    op_name: str,
    params: dict[str, Any],
    body: Callable[[], object],
) -> tuple[tuple[Path, ...], object]:
    """Admit ``params`` with online-only files allowed, then run ``body`` in
    the worker as that job: the files admission disclosed, and ``body``'s
    result."""
    with record_consent_access() as admission_access:
        guard = PathGuard([tmp_path])
        manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
        try:
            op = find(op_name)
            submission = manager.prepare_submission(op, params, guard)
            monkeypatch.setattr(manager, "_pump", lambda: None)
            snapshot = manager.submit_prepared(
                op,
                submission,
                approved_online_only=submission.require_admissible(
                    allow_online_only=True,
                    online_only_digest=submission.online_only_digest,
                ),
            )
            request = manager._jobs[snapshot.id].worker_request(
                "lease",
                tmp_path / "config.toml",
                False,
                [str(tmp_path)],
                None,
                working_copy_overrides={},
            )
        finally:
            manager.shutdown()
    admission_access.assert_disclosed(paths=submission.online_only)
    observed: list[object] = []

    class _Outcome:
        error = None
        failure_artifact = None

        def to_dict(self) -> dict[str, Any]:
            return {"status": "ok"}

    class _Operation:
        name = op_name
        command = op_name.replace("/", " ")

        def run(self, *_args: Any, **_kwargs: Any) -> _Outcome:
            observed.append(body())
            return _Outcome()

    with monkeypatch.context() as patch:
        patch.setattr(
            "wgsextract_cli.server.operations.find", lambda _name: _Operation()
        )
        patch.setattr(
            "wgsextract_cli.server.operations.params_from_json", lambda _op, p: p
        )
        patch.setattr(
            "wgsextract_cli.server.job_invocation.recorded_invocation",
            lambda *_a, **_kw: None,
        )
        with record_consent_access() as access:
            status = server_worker._run(
                {key: request[key] for key in request if key != "workspace_lease"},
                io.StringIO(""),
                io.StringIO(),
            )
        access.assert_disclosed(paths=submission.online_only)
    assert status == 0
    return submission.online_only, observed[0]


def _dense_sa_listing_worker(placeholder: Path) -> list[str]:
    return [
        sys.executable,
        "-c",
        """
import sys
from pathlib import Path
from pytest import MonkeyPatch
from tests.test_online_only_approvals import _offline
from wgsextract_cli.server.worker import main

with MonkeyPatch.context() as patch:
    _offline(patch, Path(sys.argv[1]))
    raise SystemExit(main())
""",
        str(placeholder),
    ]


def test_2536_dense_sa_listing_discloses_and_guards_online_only_sampling_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    sa = Path(f"{fasta}.sa")
    sa.write_bytes(struct.pack("<7Q", 0, 0, 0, 0, 0, 32, 800_000))
    route = "/ops/ref/dense-sa"
    params = {"ref": str(fasta), "list_files": True, "network": "off"}
    with _serve(
        tmp_path, [tmp_path], worker_command=_dense_sa_listing_worker(sa)
    ) as client:
        # An index can become online-only after admission. The worker must refuse it.
        status, job = client.request("POST", route, params)
        assert status == 202, job
        status, done = client.request("GET", f"/jobs/{job['id']}?wait=20")
        assert (status, done["status"]) == (200, "failed"), done
        assert f"Make {sa.name} available" in done["result"]["error"]["message"]

        _offline(monkeypatch, sa)
        attempts = _forbid_reads(monkeypatch, {sa})
        status, denied = client.request("POST", route, params)
        assert (status, denied.get("error", {}).get("code")) == (
            409,
            "file_online_only",
        ), denied
        assert denied["online_only"]["files"] == [sa.name]
        digest = denied["online_only"]["digest"]
        status, job = client.request(
            "POST", f"{route}?allow_online_only=1&online_only_digest={digest}", params
        )
        assert status == 202, job
        status, done = client.request("GET", f"/jobs/{job['id']}?wait=20")
        assert (status, done["status"]) == (200, "succeeded"), done
        assert done["result"]["details"]["dense_suffix_array_files"] == []
        assert not attempts


def test_2536_dense_sa_listing_needs_no_approval_for_online_only_locator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "ref.fa"
    fasta.touch()
    Path(f"{fasta}.sa").write_bytes(struct.pack("<7Q", 0, 0, 0, 0, 0, 32, 800_000))
    _offline(monkeypatch, fasta)
    attempts = _forbid_reads(monkeypatch, {fasta})
    with _serve(
        tmp_path, [tmp_path], worker_command=_dense_sa_listing_worker(fasta)
    ) as client:
        status, job = client.request(
            "POST",
            "/ops/ref/dense-sa",
            {"ref": str(fasta), "list_files": True, "network": "off"},
        )
        assert status == 202, job
        status, done = client.request("GET", f"/jobs/{job['id']}?wait=20")
        assert (status, done["status"]) == (200, "succeeded"), done
    assert not attempts


def test_2516_offline_ancestry_rerun_discloses_and_guards_the_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reflib = tmp_path / "ref"
    reference = ancestry_reference.path(str(reflib))
    reference.parent.mkdir(parents=True)
    reference.write_bytes(b"synthetic ancestry reference")
    sample = tmp_path / "sample.vcf"
    sample.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    records = tmp_path / "state" / "jobs"
    records.mkdir(parents=True)
    job = Job(
        id="interrupted-ancestry",
        op="ancestry/admixture",
        kind="job",
        status="interrupted",
        params={
            "input": str(sample),
            "ref": str(reflib),
            "outdir": str(tmp_path),
            "network": "off",
            "download": False,
        },
    )
    save_record(records, job.record())
    opened = tmp_path / "reference-opened.txt"
    worker = [
        sys.executable,
        "-c",
        """
import os, sys
from pathlib import Path
from pytest import MonkeyPatch
from tests.test_online_only_approvals import _offline
from wgsextract_cli.server.worker import main

reference = Path(sys.argv[1])
opened = Path(sys.argv[2])

def audit(event, args):
    if event == 'open' and isinstance(args[0], (str, bytes)):
        if Path(os.fsdecode(args[0])) == reference:
            with opened.open('a', encoding='utf-8') as log:
                log.write('open\\n')

with MonkeyPatch.context() as patch:
    _offline(patch, reference)
    sys.addaudithook(audit)
    raise SystemExit(main())
""",
        str(reference),
        str(opened),
    ]
    with _serve(tmp_path, [tmp_path], worker_command=worker) as client:
        route = f"/jobs/{job.id}/rerun"
        # Only the worker sees the placeholder: it can go online-only after
        # admission. The real worker must still refuse before the first open.
        assert client.request("GET", route) == (200, {"kind": "offline"})
        status, retry = client.request("POST", f"{route}?offline=1")
        assert status == 202
        _, refused = client.request("GET", f"/jobs/{retry['id']}?wait=20")
        assert refused["status"] == "failed", refused
        assert (
            f"Make {reference.name} available on this device first."
            in refused["result"]["error"]["message"]
        )
        assert not opened.exists()

        # Now admission and review also see it. Only approval of the exact
        # disclosed file gets as far as hashing its (deliberately invalid) pin.
        _offline(monkeypatch, reference)
        attempts = _forbid_reads(monkeypatch, {reference})
        status, review = client.request("GET", route)
        assert (status, review["error"]["code"]) == (409, "file_online_only")
        assert review["online_only"]["files"] == [reference.name]
        assert client.request("POST", f"{route}?offline=1") == (409, review)
        digest = review["online_only"]["digest"]
        status, approved = client.request(
            "POST", f"{route}?offline=1&allow_online_only=1&online_only_digest={digest}"
        )
        assert status == 202
        _, done = client.request("GET", f"/jobs/{approved['id']}?wait=20")
        assert done["status"] == "failed", done
        assert "pinned SHA-256" in done["result"]["error"]["message"]
        assert opened.read_text(encoding="utf-8").splitlines() == ["open"]
        assert attempts == []


def test_2516_offline_pgs_rerun_discloses_only_possible_calibration_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reflib = tmp_path / "ref"
    reference = pgs_reference.path(str(reflib))
    reference.parent.mkdir(parents=True)
    reference.touch()
    _use_library(tmp_path, monkeypatch, reflib)
    scoring = tmp_path / "custom.txt"
    scoring.write_text("custom uncalibrated weights", encoding="utf-8")
    sample = tmp_path / "sample.vcf"
    sample.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    records = tmp_path / "state" / "jobs"
    records.mkdir(parents=True)
    job = Job(
        id="interrupted-pgs",
        op="health/pgs",
        kind="job",
        status="interrupted",
        params={
            "input": str(sample),
            "build": "GRCh38",
            "scoring_file": str(scoring),
            "outdir": str(tmp_path),
            "network": "off",
            "download": False,
        },
    )
    save_record(records, job.record())
    with _serve(tmp_path, [tmp_path]) as client:
        route = f"/jobs/{job.id}/rerun"
        with monkeypatch.context() as patch:
            _offline(patch, reference)
            attempts = _forbid_reads(patch, {reference})
            assert client.request("GET", route) == (200, {"kind": "offline"})
            assert attempts == []

        # An online-only scoring file has an unknown pin, not a known absence
        # of calibration. Review and admission stay conservative without reading it.
        _offline(monkeypatch, reference, scoring)
        attempts = _forbid_reads(monkeypatch, {reference, scoring})
        status, review = client.request("GET", route)
        assert (status, review["error"]["code"]) == (409, "file_online_only")
        assert set(review["online_only"]["files"]) == {scoring.name, reference.name}
        assert client.request("POST", f"{route}?offline=1") == (409, review)
        assert attempts == []


@pytest.mark.parametrize("cli", [False, True], ids=["server", "cli"])
def test_haplogrep_requires_exact_online_only_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli: bool
) -> None:
    tree_id = haplogrep_trees.DEFAULT_TREE
    tree = haplogrep_trees.tree_location(tree_id, tmp_path)
    content = b"synthetic tree.yaml"
    tree.path.parent.mkdir(parents=True)
    tree.path.write_bytes(content)
    monkeypatch.setitem(
        haplogrep_trees.MANIFEST["trees"][tree_id],
        "files",
        {
            tree.path.name: {
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        },
    )
    _offline(monkeypatch, tree.path)

    approved = frozenset({execution_context.online_only_key(tree.path)})
    with (
        monkeypatch.context() as patch,
        execution_context.bound(server_job=not cli, cli_run=cli),
    ):
        attempts = _forbid_reads(patch, {tree.path})
        with pytest.raises(OnlineOnlyError, match="Make tree.yaml available"):
            haplogrep_trees.ensure_tree(tree_id, tmp_path)
        with (
            execution_context.bound(approved_online_only=approved),
            online_only.local_reads_only(),
            pytest.raises(OnlineOnlyError, match="Make tree.yaml available"),
        ):
            haplogrep_trees.ensure_tree(tree_id, tmp_path)
        assert attempts == []

    with execution_context.bound(
        server_job=not cli, cli_run=cli, approved_online_only=approved
    ):
        assert haplogrep_trees.ensure_tree(tree_id, tmp_path) == tree


def test_2516_template_discovery_skips_an_unapproved_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud_root = tmp_path / "cloud" / "raw_file_templates"
    local_root = tmp_path / "local" / "raw_file_templates"
    cloud = cloud_root / "body" / "Ancestry_V2ab.txt.delta.gz"
    base = cloud_root / "body" / "Ancestry_V2cd.txt"
    local = local_root / "body" / "Ancestry_V2ab.txt"
    cloud.parent.mkdir(parents=True)
    local.parent.mkdir(parents=True)
    cloud.write_bytes(gzip.compress(b"#base\tAncestry_V2cd\n=1\n"))
    base.write_bytes(b"rs1\t1\t100\n")
    local.write_bytes(b"rs1\t1\t100\n")
    _offline(monkeypatch, cloud)
    roots = (cloud_root, local_root)

    with monkeypatch.context() as patch, execution_context.bound(server_job=True):
        attempts = _forbid_reads(patch, {cloud})
        assert local in templates.template_resource_paths(roots, "Ancestry_V2ab")
        assert templates.delta_bases(cloud) == []
        assert attempts == []

    approved = frozenset({execution_context.online_only_key(cloud)})
    with execution_context.bound(server_job=True, approved_online_only=approved):
        selected = templates.template_resource_paths(roots, "Ancestry_V2ab")
        assert cloud in selected
        assert base in selected


def test_2516_chain_lookup_uses_the_local_pin_after_an_unapproved_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = tmp_path / "cloud" / targets.HG19_TO_HG38_CHAIN.name
    local = tmp_path / "local" / "downloads" / cloud.name
    cloud.parent.mkdir(parents=True)
    local.parent.mkdir(parents=True)
    content = b"synthetic pinned chain"
    cloud.write_bytes(content)
    local.write_bytes(content)
    source = targets.ChainSource(cloud.name, (), hashlib.sha256(content).hexdigest())
    _offline(monkeypatch, cloud)
    attempts = _forbid_reads(monkeypatch, {cloud})

    with execution_context.bound(server_job=True):
        assert (
            targets.installed_chain_copy(source, (cloud.parent, tmp_path / "local"))
            == local
        )
        with pytest.raises(OnlineOnlyError, match="Make .* available"):
            targets.hg19_to_hg38_chain(str(cloud.parent))
    assert attempts == []


def test_2274_approved_bam_index_does_not_let_signature_search_read_other_fai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Approving a BAM's online-only index doesn't approve an unrelated library
    FASTA's online-only .fai for find_fasta_by_signature or, for health/pgx,
    matching_alignment_fastas."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    other = _fasta(genomes, "a_other.fa", _HG19_CHR1)
    match = _fasta(genomes, "hg38.fa", _HG38_CHR1)
    sample = tmp_path / "sample"
    sample.mkdir()
    bam = _write_bam_with_m5(
        sample / "sample.bam", "chr1", _HG38_CHR1, hashlib.md5(b"A" * 50).hexdigest()
    )
    bai = sample / "sample.bam.bai"
    bai.write_bytes(b"BAI\x01")
    other_fai = Path(f"{other}.fai")
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, bai, other_fai)

    def select() -> tuple[str | None, list[str]]:
        library = ReferenceLibrary(
            None,
            sequence_signature({"chr1": _HG38_CHR1}),
            skip_full_search=True,
            verify_download=False,
        )
        return library.fasta, library.matching_alignment_fastas({"chr1": _HG38_CHR1})

    disclosed, selected = run_approved_job(
        tmp_path,
        monkeypatch,
        "bam/to-cram",
        {"input": str(bam), "outdir": str(tmp_path / "out")},
        select,
    )

    assert disclosed == (bai,)
    assert selected == (str(match), [str(match)])


def test_2274_approved_vcf_does_not_let_body_sampling_read_other_references(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confirming a buildless online-only VCF for annotate custom, which reads
    no FASTA for it, approves only the VCF: REF-base sampling skips an
    online-only hg19 FASTA and uses the local hg38 one."""
    reflib = tmp_path / "reflib"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)
    online = _fasta(genomes, "a_hg19.fa", _HG19_CHR1)
    local = _fasta(genomes, "z_hg38.fa", _HG38_CHR1)
    vcf = tmp_path / "sample" / "sample.vcf"
    vcf.parent.mkdir()
    vcf.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(f"chr1\t{pos}\t.\tA\tG\t.\tPASS\t.\n" for pos in range(1, 13)),
        encoding="utf-8",
    )
    _use_library(tmp_path, monkeypatch, reflib)
    _offline(monkeypatch, vcf, online)
    faidx: list[str] = []

    def fake_run_command(
        cmd: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        assert cmd[1] == "faidx", cmd
        # Model the native tool's FASTA open; the Python audit hook cannot see it.
        with Path(cmd[2]).open("rb"):
            faidx.append(cmd[2])
        stdout = "".join(f">{region}\nA\n" for region in cmd[3:])
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(vcf_reference, "get_tool_path", lambda name: name)
    monkeypatch.setattr(vcf_reference, "run_command", fake_run_command)

    disclosed, detection = run_approved_job(
        tmp_path,
        monkeypatch,
        "annotate/custom",
        {"vcf_input": str(vcf), "outdir": str(tmp_path / "out")},
        lambda: vcf_reference.identify_vcf_reference(vcf, ref_lib_dir=str(reflib)),
    )

    assert disclosed == (vcf,)
    assert faidx == [str(local)]
    assert isinstance(detection, vcf_reference.VcfReferenceDetection)
    assert detection.build == "hg38"


def test_2274_yfull_preflight_does_not_open_an_online_only_ref_fai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """y-mt-extract's explicit --ref check treats an
    online-only .fai as absent instead of downloading it."""
    fasta = _fasta(tmp_path, "hg38.fa", _HG38_CHR1)
    fai = Path(f"{fasta}.fai")
    _offline(monkeypatch, fai)
    attempts = _forbid_reads(monkeypatch, {fai})

    header = f"@SQ\tSN:chr1\tLN:{_HG38_CHR1 + 1}\n"
    source = y_mt_reference(fasta, header, PathGuard([tmp_path]), cram=False)
    assert source.reference.fasta == fasta
    assert not source.reference.lengths and source.clash is None
    assert attempts == []


@needs_tools("bcftools")
def test_2351_granite_qc_does_not_hash_an_online_only_library_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """qc vcf --engine granite names the library's FASTA for provenance only, so it
    doesn't read a managed online-only FASTA to verify its SHA-256."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    fasta = _fasta(genomes, "hg38.fa", _HG38_CHR1)
    _write_download_manifest(fasta)
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    granite = python_tool(
        tmp_path / "bin",
        "granite",
        "import sys, json, pathlib\n"
        "out = sys.argv[sys.argv.index('-o') + 1]\n"
        "pathlib.Path(out).write_text(json.dumps({'HG002': {'TiTv': 2.0}}))\n",
    )
    monkeypatch.setattr(
        "wgsextract_cli.commands.vcf.qc_tools.get_tool_path",
        lambda tool: str(granite) if tool == "granite" else tool,
    )
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, fasta)
    attempts = _forbid_reads(monkeypatch, {fasta})

    result = api.qc.vcf(
        QcVcfParams(engine="granite", vcf_input=vcf, outdir=tmp_path / "out")
    )

    reference = result.provenance.reference
    assert reference is not None
    assert (reference.path, reference.build) == (str(fasta), "hg38")
    assert attempts == []


def test_2351_y_mt_extract_t2t_discloses_the_online_only_t2t_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Admission names the T2T CHM13 v2.0 FASTA and aligner index that
    ``reads extract --region ymt --t2t`` realigns to when they are online-only, so
    the job asks first and the estimate warns rather than calling the FASTA
    unindexable."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    t2t = genomes / "chm13v2.0.fa.gz"
    t2t.write_bytes(b"")
    for suffix in (".fai", ".gzi", ".bwt"):
        Path(f"{t2t}{suffix}").write_bytes(b"")
    (genomes / "chm13v2.0.dict").write_bytes(b"")
    bwt = Path(f"{t2t}.bwt")
    bam = _write_bam_with_m5(
        tmp_path / "sample.bam", "chr1", _HG38_CHR1, hashlib.md5(b"A").hexdigest()
    )
    Path(f"{bam}.bai").write_bytes(b"BAI\x01")
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, t2t, bwt)
    attempts = _forbid_reads(monkeypatch, {t2t, bwt})
    params = {
        "region": "ymt",
        "input": str(bam),
        "t2t": True,
        "outdir": str(tmp_path / "out"),
    }
    guard = PathGuard([tmp_path])
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        submission = manager.prepare_submission(find("reads/extract"), params, guard)
        rows = estimate({"op": "reads/extract", "params": params}, guard, manager)[
            "diagnostics"
        ]
    finally:
        manager.shutdown()

    assert set(submission.online_only_fields) == {("ref", t2t), ("ref", bwt)}
    warned = {row["path"] for row in rows if row["code"] == "input_online_only"}
    assert {str(t2t), str(bwt)} <= warned
    # Not sniffed for BGZF, so not reported as unindexable.
    assert not [
        row for row in rows if row["path"] == str(t2t) and row["severity"] == "error"
    ]
    assert attempts == []


def test_2351_chip_reference_lookup_skips_unapproved_online_only_fastas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """info chip's FASTA lookup in the default library skips a FASTA whose
    bytes or .fai are online-only unless the job was approved to read them."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    online_body = _fasta(genomes, "a_hg38.fa", _HG38_CHR1)
    online_index = _fasta(genomes, "b_hg38.fa", _HG38_CHR1)
    local = _fasta(genomes, "z_hg38.fa", _HG38_CHR1)
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, online_body, Path(f"{online_index}.fai"))
    attempts = _forbid_reads(monkeypatch, {online_body, Path(f"{online_index}.fai")})

    assert find_local_fasta_for_build("hg38") == local
    assert find_local_fasta_for_build("hg38", online_body) is None
    assert attempts == []
    approved = frozenset(
        execution_context.online_only_key(path)
        for path in (online_body, Path(f"{online_body}.fai"))
    )
    with execution_context.bound(approved_online_only=approved):
        assert find_local_fasta_for_build("hg38") == online_body


def test_2351_chip_reference_lookup_lists_a_bounded_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genomes folder with more files than a reference probe lists (256)
    is skipped after 257 entries, not enumerated in full."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    _fasta(genomes, "hg38.fa", _HG38_CHR1)
    for number in range(300):
        (genomes / f"note{number:03}.txt").write_bytes(b"")
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    listed: list[str] = []
    real_scandir = os.scandir

    class _Counted:
        def __init__(self, path: Any = ".") -> None:
            self._listing = real_scandir(path)

        def __enter__(self) -> _Counted:
            self._listing.__enter__()
            return self

        def __exit__(self, *exc: Any) -> Any:
            return self._listing.__exit__(*exc)

        def __iter__(self) -> _Counted:
            return self

        def __next__(self) -> os.DirEntry[Any]:
            entry = next(self._listing)
            listed.append(entry.name)
            return entry

        def close(self) -> None:
            self._listing.close()

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", _Counted)
        assert find_local_fasta_for_build("hg38") is None
    assert len(listed) == 257


@pytest.mark.parametrize("command", ["align", "realign"])
@pytest.mark.parametrize("cli_run", [False, True], ids=["server", "cli"])
def test_2351_alignment_refuses_an_undisclosed_online_only_library_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, cli_run: bool
) -> None:
    """Admission doesn't disclose aligner indexes for a library-selected FASTA."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    fasta = _fasta(genomes, "hg38.fa", _HG38_CHR1)
    _write_download_manifest(fasta)
    # The CLI's FASTA guard would already refuse an online-only FASTA. Use
    # an aligner index to exercise the later guard; keep the server FASTA case.
    cloud = Path(f"{fasta}.ann") if cli_run else fasta
    if cli_run:
        cloud.touch()
    reads = tmp_path / "reads.fastq"
    reads.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, cloud)
    attempts = _forbid_reads(monkeypatch, {cloud})
    options: dict[str, Any] = {
        "r1": reads,
        "ref": tmp_path / "reflib",
        "outdir": tmp_path / "out",
        "aligner": "bwa",
        "native_aligners": "off",
    }

    with execution_context.bound(server_job=not cli_run, cli_run=cli_run):
        result = (
            api.reads.align(api.ReadsAlignParams(**options), check=False)
            if command == "align"
            else api.reads.realign(
                api.ReadsRealignParams(input=reads, **options), check=False
            )
        )

    assert result.error is not None
    if cli_run:
        assert "--allow-online-only PATH" in result.error.message
        assert str(cloud) in result.error.message
    else:
        # A job's fields, not the CLI's flags.
        assert "hg38.fa is online-only" in result.error.message
        assert "choose hg38.fa as ref so the job" in result.error.message
        assert "--ref" not in result.error.message
    assert attempts == []


def test_2351_alignment_discloses_and_then_accepts_an_explicit_refs_aligner_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit --ref's online-only aligner index is disclosed at
    admission, so once approved the worker aligns to it."""
    fasta = _fasta(tmp_path, "hg38.fa", _HG38_CHR1)
    bwt = Path(f"{fasta}.bwt")
    bwt.write_bytes(b"")
    reads = tmp_path / "reads.fastq"
    reads.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    _offline(monkeypatch, bwt)

    disclosed, refused = run_approved_job(
        tmp_path,
        monkeypatch,
        "reads/align",
        {"r1": str(reads), "ref": str(fasta), "outdir": str(tmp_path / "out")},
        lambda: refuse_unapproved_online_only_reference(fasta),
    )

    assert disclosed == (bwt,)
    assert refused is None


@pytest.mark.parametrize(
    "aligner",
    [
        "minimap2",
        pytest.param(
            "bonefish",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="bonefish requires WSL on Windows"
            ),
        ),
    ],
)
def test_2351_long_read_realign_refuses_an_undisclosed_online_only_library_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aligner: str
) -> None:
    """reads realign of ONT reads with no ref maps to the library FASTA the
    input's signature matches; admission doesn't name it, so a server job
    stops, before extracting the reads, when it is online-only."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    fasta = _fasta(genomes, "hg38.fa", _HG38_CHR1)
    _write_download_manifest(fasta)
    bam = _write_bam_with_m5(
        tmp_path / "sample.bam", "chr1", _HG38_CHR1, hashlib.md5(b"A" * 50).hexdigest()
    )
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, fasta)
    attempts = _forbid_reads(monkeypatch, {fasta})
    pipelines: list[object] = []
    monkeypatch.setattr(
        "wgsextract_cli.commands.realignment.long_reads.run_pipeline",
        lambda commands, **_kwargs: pipelines.append(commands),
    )

    with execution_context.bound(server_job=True):
        result = api.reads.realign(
            api.ReadsRealignParams(
                input=bam, platform="ont", aligner=aligner, outdir=tmp_path / "out"
            ),
            check=False,
        )

    assert result.error is not None
    assert "hg38.fa is online-only" in result.error.message
    assert attempts == []
    assert pipelines == []


def test_2351_online_only_bam_discloses_every_online_only_library_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An online-only BAM's header can't be read at admission, so the FASTA
    bam to-cram's worker selects for it is unknown: the 409 names every
    online-only FASTA it may use, and an approval covers them."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    fasta = _fasta(genomes, "hg38.fa", _HG38_CHR1)
    local = _fasta(genomes, "hg19.fa", _HG19_CHR1)
    (tmp_path / "sample").mkdir()
    bam = _write_bam_with_m5(
        tmp_path / "sample" / "sample.bam",
        "chr1",
        _HG38_CHR1,
        hashlib.md5(b"A" * 50).hexdigest(),
    )
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, bam, fasta)
    attempts = _forbid_reads(monkeypatch, {bam, fasta})
    params = {"input": str(bam), "outdir": str(tmp_path / "out")}
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        submission = manager.prepare_submission(
            find("bam/to-cram"), params, PathGuard([tmp_path])
        )
    finally:
        manager.shutdown()

    assert submission.online_only == (bam, fasta)
    with pytest.raises(RequestError) as refused:
        submission.require_admissible()
    assert (refused.value.status, refused.value.code) == (409, "file_online_only")
    assert "sample.bam, hg38.fa" in str(refused.value)
    assert local not in submission.online_only
    assert attempts == []


def test_2351_alignment_discloses_and_refuses_an_online_only_dense_suffix_array(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wgse-bwa's capability probe checksums the FASTA's dense suffix-array
    file (.wgse-sa16), so an online-only one is disclosed with an explicit
    ref and refused, undisclosed, before the probe."""
    fasta = _fasta(tmp_path, "hg38.fa", _HG38_CHR1)
    dense = Path(f"{fasta}.wgse-sa16")
    dense.write_bytes(b"")
    reads = tmp_path / "reads.fastq"
    reads.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    _offline(monkeypatch, dense)
    params = {"r1": str(reads), "ref": str(fasta), "outdir": str(tmp_path / "out")}
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        submission = manager.prepare_submission(
            find("reads/align"), params, PathGuard([tmp_path])
        )
    finally:
        manager.shutdown()

    assert submission.online_only == (dense,)
    with (
        execution_context.bound(server_job=True),
        pytest.raises(UsageError, match=r"hg38\.fa\.wgse-sa16 is online-only"),
    ):
        refuse_unapproved_online_only_reference(fasta)


def test_2351_alignment_ignores_an_online_only_partial_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leftover online-only partial download beside a local FASTA isn't read
    by any tool, so it is neither disclosed nor refused."""
    fasta = _fasta(tmp_path, "hg38.fa", _HG38_CHR1)
    partials = [Path(f"{fasta}{suffix}") for suffix in (".partial", ".partial.source")]
    for partial in partials:
        partial.write_bytes(b"")
    reads = tmp_path / "reads.fastq"
    reads.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    _offline(monkeypatch, *partials)
    params = {"r1": str(reads), "ref": str(fasta), "outdir": str(tmp_path / "out")}
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        submission = manager.prepare_submission(
            find("reads/align"), params, PathGuard([tmp_path])
        )
    finally:
        manager.shutdown()

    assert submission.online_only == ()
    with execution_context.bound(server_job=True):
        refuse_unapproved_online_only_reference(fasta)


@needs_tools("bcftools", "bgzip", "tabix")
def test_2351_vcf_annotate_job_does_not_hash_an_online_only_library_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """annotate custom's ReferenceLibrary (annotation_context) names the
    library's managed FASTA without reading it; a server job doesn't hash an
    online-only one it wasn't approved to read, which would download it."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    fasta = _fasta(genomes, "hg38.fa", _HG38_CHR1)
    _write_download_manifest(fasta)
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\n",
        encoding="utf-8",
    )
    table = tmp_path / "reflib" / "All_SNPs_hg38_ref.tab"
    table.write_text("#CHROM\tPOS\tID\nchr1\t10\trsFixture\n", encoding="utf-8")
    run_command(["bgzip", str(table)])
    table = Path(f"{table}.gz")
    run_command(["tabix", "-s", "1", "-b", "2", "-e", "2", str(table)])
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, fasta)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[fasta])
    request_path = "/ops/annotate/custom?wait=30"
    with (
        scoped_config(tmp_path / "config.toml"),
        _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client,
        record_consent_access() as admission_access,
    ):
        status, job = client.request(
            "POST",
            request_path,
            {"vcf_input": str(vcf), "outdir": str(tmp_path / "out")},
        )
    read_worker_access(trace).assert_disclosed()
    admission_access.assert_disclosed(urls=[client.url + request_path])
    assert status == 200 and job["status"] == "succeeded", job
    with gzip.open(
        tmp_path / "out" / "annotated.vcf.gz", "rt", encoding="utf-8"
    ) as out:
        assert "chr1\t10\trsFixture\t" in out.read()


def test_2351_vep_run_discloses_the_library_fasta_it_passes_for_a_vcf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """annotate vep passes the library's FASTA to VEP (--fasta) for a VCF input
    too, so admission discloses an online-only one."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    fasta = _fasta(genomes, "hg38.fa", _HG38_CHR1)
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\n",
        encoding="utf-8",
    )
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, fasta)
    params = {"input": str(vcf), "outdir": str(tmp_path / "out")}
    manager = JobManager(tmp_path / "state", config_path=tmp_path / "config.toml")
    try:
        submission = manager.prepare_submission(
            find("annotate/vep"), params, PathGuard([tmp_path])
        )
    finally:
        manager.shutdown()

    assert submission.online_only == (fasta,)


@needs_tools("bwa", "samtools")
def test_2351_server_job_does_not_open_an_online_only_download_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trace admission and a real alignment worker with an online-only manifest."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    sequence = "ACGT" * 30
    fasta = write_fasta(genomes / "hg38.fa", {"chr1": sequence * 10})
    run_command(["bwa", "index", str(fasta)])
    manifest = _write_download_manifest(fasta)
    reads = tmp_path / "reads.fastq"
    reads.write_text(f"@r1\n{sequence}\n+\n{'I' * len(sequence)}\n", encoding="utf-8")
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, manifest)
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[manifest])
    request_path = "/ops/reads/align?wait=30&full=1"
    with (
        scoped_config(tmp_path / "config.toml"),
        _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client,
        record_consent_access() as admission_access,
    ):
        status, job = client.request(
            "POST",
            request_path,
            {
                "r1": str(reads),
                "ref": str(tmp_path / "reflib"),
                "outdir": str(tmp_path / "out"),
                "aligner": "bwa",
                "native_aligners": "off",
                "threads": 1,
            },
        )
    read_worker_access(trace).assert_disclosed()
    admission_access.assert_disclosed(urls=[client.url + request_path])
    assert status == 200 and job["status"] == "succeeded", job
    assert job["result"]["provenance"]["reference"]["path"] == str(fasta)


def test_reference_library_verify_fasta_refuses_unapproved_cli_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a local library FASTA and an online-only .download.json manifest,
    admission discloses neither file. A server job skips verification,
    whereas the CLI refuses unless the exact manifest was approved."""
    genomes = tmp_path / "reflib" / "genomes"
    genomes.mkdir(parents=True)
    fasta = _fasta(genomes, "hg38.fa", _HG38_CHR1)
    manifest = _write_download_manifest(fasta)
    reads = tmp_path / "reads.fastq"
    reads.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    _use_library(tmp_path, monkeypatch, tmp_path / "reflib")
    _offline(monkeypatch, manifest)
    hashed: list[Path] = []
    real_file_digest = download_manifest.file_digest

    def record_digest(path: Path, cancel: Any = None) -> tuple[str, int]:
        hashed.append(path)
        return real_file_digest(path, cancel)

    monkeypatch.setattr(download_manifest, "file_digest", record_digest)

    with monkeypatch.context() as patch:
        attempts = _forbid_reads(patch, {manifest})
        disclosed, selected = run_approved_job(
            tmp_path,
            monkeypatch,
            "reads/align",
            {
                "r1": str(reads),
                "ref": str(tmp_path / "reflib"),
                "outdir": str(tmp_path / "out"),
            },
            lambda: ReferenceLibrary(tmp_path / "reflib", None).fasta,
        )

    assert disclosed == ()
    assert selected == str(fasta)
    assert hashed == []
    assert attempts == []

    with monkeypatch.context() as patch, execution_context.bound(cli_run=True):
        attempts = _forbid_reads(patch, {manifest})
        with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH") as error:
            ReferenceLibrary(tmp_path / "reflib", None)
        assert str(manifest) in str(error.value)
        assert attempts == []

    with execution_context.bound(
        cli_run=True,
        approved_online_only=frozenset({execution_context.online_only_key(manifest)}),
    ):
        cli_library = ReferenceLibrary(tmp_path / "reflib", None)
        assert cli_library.fasta == str(fasta)
    assert hashed == [fasta]


def _gene_test_bam(path: Path) -> Path:
    sam = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:chr1\tLN:{_HG38_CHR1}",
        "@SQ\tSN:chr17\tLN:83257441",
        f"r1\t0\tchr17\t43045000\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}",
    ]
    return Path(sam_to_bam(sam, path))


def _write_gene_map_tsv(reflib: Path, build: str = "hg38") -> Path:
    downloads = reflib / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    tsv = downloads / f"genes_{build}.tsv"
    tsv.write_text(
        "symbol\tchrom\tstart\tend\nBRCA1\tchr17\t43044295\t43125483\n",
        encoding="utf-8",
    )
    return tsv


def _write_brca1_transcripts(reflib: Path, build: str = "hg38") -> tuple[Path, Path]:
    downloads = reflib / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    bed = downloads / f"transcripts_{build}.bed.gz"
    transcript = gene_models.Transcript(
        symbol="BRCA1",
        accession="NM_007294",
        chrom="chr17",
        strand="-",
        start=43044294,
        end=43125483,
        cds=(43045677, 43124115),
        exons=((43044294, 43045802), (43124016, 43125483)),
    )
    gene_models.write_transcripts(
        [transcript],
        bed,
        [f"Transcripts of UCSC refGene ({build}), test fixture."],
    )
    return bed, Path(f"{bed}.tbi")


@needs_tools("samtools")
def test_2629_gene_operations_disclose_and_guard_online_only_gene_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2629 Class A: every --gene operation discloses online-only genes_<build>.tsv
    at /v1/estimate and /v1/ops/..., refuses in the worker without approval, and
    succeeds cleanly once approved."""
    reflib = tmp_path / "reflib"
    genes_tsv = _write_gene_map_tsv(reflib, "hg38")
    bam = _gene_test_bam(tmp_path / "sample.bam")
    _use_library(tmp_path, monkeypatch, reflib)
    _offline(monkeypatch, genes_tsv)

    outdir = tmp_path / "out"
    cases: tuple[tuple[str, dict[str, Any]], ...] = (
        ("reads/subset", {"input": str(bam), "outdir": str(outdir), "fraction": 1.0, "gene": "BRCA1"}),
        ("reads/extract", {"input": str(bam), "outdir": str(outdir), "gene": "BRCA1"}),
        ("bam/to-cram", {"input": str(bam), "outdir": str(outdir), "gene": "BRCA1"}),
        ("bam/to-bam", {"input": str(bam), "outdir": str(outdir), "gene": "BRCA1"}),
        ("bam/unalign", {"input": str(bam), "outdir": str(outdir), "gene": "BRCA1"}),
        ("reads/sort", {"input": str(bam), "outdir": str(outdir), "gene": "BRCA1"}),
    )  # fmt: skip

    # Worker refuses unapproved reads of genes_hg38.tsv with zero file opens.
    with monkeypatch.context() as patch, execution_context.bound(server_job=True):
        attempts = _forbid_reads(patch, {genes_tsv})
        with pytest.raises(OnlineOnlyError, match="genes_hg38.tsv"):
            gene_map.gene_coords(str(reflib), "BRCA1", "hg38")
        assert attempts == []

    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[genes_tsv])
    with (
        scoped_config(tmp_path / "config.toml"),
        _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client,
    ):
        digests: dict[str, str] = {}
        for op_name, params in cases:
            with record_consent_access() as admission_access:
                est_status, est = client.request(
                    "POST", "/estimate", {"op": op_name, "params": params}
                )
                op_status, refusal = client.request("POST", f"/ops/{op_name}", params)
            admission_access.assert_disclosed(
                urls=[client.url + "/estimate", client.url + f"/ops/{op_name}"]
            )
            assert est_status == 200, (op_name, est)
            online_paths = [
                item["path"]
                for item in est["diagnostics"]
                if item["code"] == "input_online_only"
            ]
            assert str(genes_tsv) in online_paths, (op_name, est["diagnostics"])
            assert est.get("online_only_digest"), (op_name, est)

            assert op_status == 409, (op_name, refusal)
            assert refusal["error"]["code"] == "file_online_only"
            assert refusal["online_only"]["files"] == ["genes_hg38.tsv"]
            assert refusal["online_only"]["digest"] == est["online_only_digest"]
            digests[op_name] = refusal["online_only"]["digest"]

        # When --region overrides --gene, genes_hg38.tsv is not read or disclosed.
        reg_status, reg_est = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/subset",
                "params": {
                    "input": str(bam),
                    "outdir": str(outdir),
                    "fraction": 1.0,
                    "region": "chr17:43044295-43125483",
                    "gene": "BRCA1",
                },
            },
        )
        assert reg_status == 200
        assert not any(
            item["code"] == "input_online_only" for item in reg_est["diagnostics"]
        )

        # Approved execution succeeds end-to-end and reads only the disclosed file.
        approved_path = (
            f"/ops/reads/subset?wait=30&allow_online_only=1"
            f"&online_only_digest={digests['reads/subset']}"
        )
        ok_status, job = client.request("POST", approved_path, cases[0][1])

    read_worker_access(trace).assert_disclosed(paths=[genes_tsv])
    assert ok_status == 200 and job["status"] == "succeeded", job
    assert (outdir / "sample_subset.bam").is_file()


@needs_tools("samtools")
def test_2629_gene_operation_discloses_gene_maps_when_input_is_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2629 Class A: when the BAM input is also online-only, admission does not
    read the BAM header and discloses candidate build gene maps without opens."""
    reflib = tmp_path / "reflib"
    genes_hg38 = _write_gene_map_tsv(reflib, "hg38")
    genes_hg19 = _write_gene_map_tsv(reflib, "hg19")
    bam = _gene_test_bam(tmp_path / "sample.bam")
    _use_library(tmp_path, monkeypatch, reflib)
    _offline(monkeypatch, bam, genes_hg38, genes_hg19)

    with (
        scoped_config(tmp_path / "config.toml"),
        _serve(tmp_path, [tmp_path], network="off") as client,
        record_consent_access() as admission_access,
    ):
        status, refusal = client.request(
            "POST",
            "/ops/reads/extract",
            {"input": str(bam), "outdir": str(tmp_path / "out"), "gene": "BRCA1"},
        )
    admission_access.assert_disclosed(urls=[client.url + "/ops/reads/extract"])
    assert status == 409 and refusal["error"]["code"] == "file_online_only"
    assert set(refusal["online_only"]["files"]) >= {
        "sample.bam",
        "genes_hg38.tsv",
        "genes_hg19.tsv",
    }


@needs_tools("bgzip", "tabix")
def test_2629_info_gene_discloses_and_guards_online_only_transcripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2629 Class B: info/gene discloses online-only transcripts_<build>.bed.gz
    and .tbi at /v1/estimate and /v1/ops/info/gene, refuses in the worker without
    approval (including before invoking tabix), and succeeds once approved."""
    reflib = tmp_path / "reflib"
    bed, tbi = _write_brca1_transcripts(reflib, "hg38")
    _use_library(tmp_path, monkeypatch, reflib)
    _offline(monkeypatch, bed, tbi)

    # Worker guards refuse both read_transcripts (before tabix) and source_note.
    with monkeypatch.context() as patch, execution_context.bound(server_job=True):
        attempts = _forbid_reads(patch, {bed, tbi})
        tabix_called = False

        def fail_if_tabix(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal tabix_called
            tabix_called = True
            raise AssertionError(
                "tabix must not be invoked for online-only transcripts"
            )

        patch.setattr(gene_models, "run_command", fail_if_tabix)
        with pytest.raises(OnlineOnlyError, match="transcripts_hg38.bed.gz"):
            gene_models.read_transcripts(bed, "chr17", 43044294, 43125483, "BRCA1")
        with (
            execution_context.bound(
                approved_online_only=frozenset({execution_context.online_only_key(bed)})
            ),
            pytest.raises(OnlineOnlyError, match=r"transcripts_hg38\.bed\.gz\.tbi"),
        ):
            gene_models.read_transcripts(bed, "chr17", 43044294, 43125483, "BRCA1")
        with pytest.raises(OnlineOnlyError, match="transcripts_hg38.bed.gz"):
            gene_models.source_note(bed)
        assert not tabix_called
        assert attempts == []

    params = {"gene": "BRCA1", "outdir": str(tmp_path / "out")}
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[bed, tbi])
    with (
        scoped_config(tmp_path / "config.toml"),
        _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client,
    ):
        with record_consent_access() as admission_access:
            est_status, est = client.request(
                "POST", "/estimate", {"op": "info/gene", "params": params}
            )
            op_status, refusal = client.request("POST", "/ops/info/gene", params)
        admission_access.assert_disclosed(
            urls=[client.url + "/estimate", client.url + "/ops/info/gene"]
        )
        assert est_status == 200, est
        online_paths = {
            item["path"]
            for item in est["diagnostics"]
            if item["code"] == "input_online_only"
        }
        assert {str(bed), str(tbi)} <= online_paths
        assert op_status == 409 and refusal["error"]["code"] == "file_online_only"
        assert set(refusal["online_only"]["files"]) == {
            "transcripts_hg38.bed.gz",
            "transcripts_hg38.bed.gz.tbi",
        }
        digest = refusal["online_only"]["digest"]
        assert digest == est["online_only_digest"]

        ok_status, job = client.request(
            "POST",
            f"/ops/info/gene?wait=30&full=1&allow_online_only=1&online_only_digest={digest}",
            params,
        )

    read_worker_access(trace).assert_disclosed(paths=[bed, tbi])
    assert ok_status == 200 and job["status"] == "succeeded", job
    transcripts = job["result"]["details"]["transcripts"]
    assert [item["accession"] for item in transcripts["items"]] == ["NM_007294"]
    assert "refGene" in transcripts["source"]


@needs_tools("bgzip", "tabix")
def test_2629_info_gene_discloses_and_guards_online_only_transcript_tbi_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2629 Class B: when only transcripts_<build>.bed.gz.tbi is online-only,
    admission discloses the .tbi, read_transcripts refuses before calling tabix,
    and approving the .tbi lets info/gene succeed."""
    reflib = tmp_path / "reflib"
    bed, tbi = _write_brca1_transcripts(reflib, "hg38")
    _use_library(tmp_path, monkeypatch, reflib)
    _offline(monkeypatch, tbi)

    with monkeypatch.context() as patch, execution_context.bound(server_job=True):
        tabix_called = False

        def fail_if_tabix(*_args: Any, **_kwargs: Any) -> Any:
            nonlocal tabix_called
            tabix_called = True
            raise AssertionError("tabix must not be invoked for online-only .tbi")

        patch.setattr(gene_models, "run_command", fail_if_tabix)
        with pytest.raises(OnlineOnlyError, match=r"transcripts_hg38\.bed\.gz\.tbi"):
            gene_models.read_transcripts(bed, "chr17", 43044294, 43125483, "BRCA1")
        assert not tabix_called

    params = {"gene": "BRCA1", "outdir": str(tmp_path / "out")}
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[tbi])
    with (
        scoped_config(tmp_path / "config.toml"),
        _serve(tmp_path, [tmp_path], network="off", worker_command=worker) as client,
    ):
        op_status, refusal = client.request("POST", "/ops/info/gene", params)
        assert op_status == 409 and refusal["error"]["code"] == "file_online_only"
        assert refusal["online_only"]["files"] == ["transcripts_hg38.bed.gz.tbi"]
        digest = refusal["online_only"]["digest"]

        ok_status, job = client.request(
            "POST",
            f"/ops/info/gene?wait=30&full=1&allow_online_only=1&online_only_digest={digest}",
            params,
        )

    read_worker_access(trace).assert_disclosed(paths=[tbi])
    assert ok_status == 200 and job["status"] == "succeeded", job
    assert [
        item["accession"] for item in job["result"]["details"]["transcripts"]["items"]
    ] == ["NM_007294"]


@needs_tools("samtools", "bgzip", "tabix")
def test_2629_info_gene_discloses_transcripts_when_input_is_online_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2629 Class B: when info/gene's BAM input is online-only, admission does
    not open the BAM header and discloses candidate build transcripts."""
    reflib = tmp_path / "reflib"
    bed38, tbi38 = _write_brca1_transcripts(reflib, "hg38")
    bed19, tbi19 = _write_brca1_transcripts(reflib, "hg19")
    bam = _gene_test_bam(tmp_path / "sample.bam")
    _use_library(tmp_path, monkeypatch, reflib)
    _offline(monkeypatch, bam, bed38, tbi38, bed19, tbi19)

    with (
        scoped_config(tmp_path / "config.toml"),
        _serve(tmp_path, [tmp_path], network="off") as client,
        record_consent_access() as admission_access,
    ):
        status, refusal = client.request(
            "POST",
            "/ops/info/gene",
            {"gene": "BRCA1", "input": str(bam), "outdir": str(tmp_path / "out")},
        )
    admission_access.assert_disclosed(urls=[client.url + "/ops/info/gene"])
    assert status == 409 and refusal["error"]["code"] == "file_online_only"
    assert set(refusal["online_only"]["files"]) >= {
        "sample.bam",
        "transcripts_hg38.bed.gz",
        "transcripts_hg38.bed.gz.tbi",
        "transcripts_hg19.bed.gz",
        "transcripts_hg19.bed.gz.tbi",
    }
