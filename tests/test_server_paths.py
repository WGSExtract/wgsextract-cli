"""Focused server paths regressions."""

import contextlib
import json as json
import os as os
import typing as typing
from collections.abc import Iterator
from pathlib import Path as Path

import pytest as pytest

from tests.server_helpers import FAKE_DIR, Client, Mcp, _serve
from tests.server_helpers import client as client
from tests.server_helpers import work as work
from tests.server_path_cases import _COMPANIONS as _COMPANIONS
from tests.server_path_cases import _DATA as _DATA
from tests.server_path_cases import _EVERY_PATH as _EVERY_PATH
from tests.server_path_cases import _IN, _RecordingFlavour
from tests.server_path_cases import _base_request as _base_request
from tests.server_path_cases import _path_value as _path_value
from wgsextract_cli.api._params import json_schema as json_schema
from wgsextract_cli.core import config
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.core.config import settings as settings
from wgsextract_cli.core.utils import UsageError as UsageError
from wgsextract_cli.server.operation_specs import (
    find_spec as find,
)
from wgsextract_cli.server.operation_specs import (
    spec_operations as operations,
)
from wgsextract_cli.server.path_guard import PathGuard as PathGuard
from wgsextract_cli.server.path_guard import RequestError as RequestError
from wgsextract_cli.server.path_guard import params_from_json as params_from_json


@pytest.fixture(scope="module")
def _rejection_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Client, Path, Path]]:
    """Module-scoped native ``wgsextractd`` daemon for read-only path-rejection tests."""
    shared_root = tmp_path_factory.mktemp("server_paths_rejection_daemon")
    shared_work = shared_root / "work"
    shared_outside = shared_root / "outside"
    shared_work.mkdir()
    shared_outside.mkdir()
    if hasattr(os, "symlink"):
        try:
            (shared_work / "escape").symlink_to(
                shared_outside, target_is_directory=True
            )
        except OSError:
            pass
    shared_config = shared_root / "config.toml"
    shared_config.write_text("", encoding="utf-8")
    with contextlib.ExitStack() as stack:
        with config.scoped_config(shared_config):
            shared_client = stack.enter_context(
                _serve(shared_root, [shared_work, FAKE_DIR])
            )
        yield shared_client, shared_work, shared_outside


def test_1711_sign_create_rejects_walk_and_implied_output_symlink_escapes(
    tmp_path,
    work,
    client,
):
    source = work / "source"
    source.mkdir()
    (source / "ordinary.txt").write_text("ordinary", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("unchanged", encoding="utf-8")
    manifest = source / "SHA256SUMS"
    link = source / "linked.txt"
    try:
        manifest.symlink_to(outside)
        link.symlink_to(outside)
    except OSError:
        pytest.skip("can't create symlinks here")
    params = {"paths": [str(source)], "outdir": str(source)}
    status, refused = client.request("POST", "/ops/sign/create", params)
    assert (status, refused["error"]["code"]) == (403, "path_not_allowed")

    manifest.unlink()
    status, job = client.request("POST", "/ops/sign/create?wait=30", params)
    assert status == 200 and job.get("status") == "failed", job
    assert "outside the folders" in job["error"]["message"].lower()
    assert not manifest.exists()
    assert outside.read_text(encoding="utf-8") == "unchanged"


def test_1711_sign_checks_implied_output_after_configured_outdir(tmp_path):
    left, right, outdir = [tmp_path / name for name in ("left", "right", "out")]
    for folder in (left, right, outdir):
        folder.mkdir()
    files = [folder / "test.txt" for folder in (left, right)]
    for path in files:
        path.write_text("test", encoding="utf-8")
    with get_config_path().open("a", encoding="utf-8") as config:
        config.write(f"\noutput_directory = {json.dumps(str(outdir))}\n")
    with _serve(tmp_path, [left, right, outdir]) as client:
        status, job = client.request(
            "POST", "/ops/sign/create?wait=30", {"paths": [str(path) for path in files]}
        )
    assert status == 200 and job.get("status") == "succeeded", job
    assert (outdir / "SHA256SUMS").is_file()
    assert not (tmp_path / "SHA256SUMS").exists()


def test_2552_serve_resolves_configured_default_outdir(tmp_path: Path, work: Path):
    outdir = tmp_path / "out"
    outdir.mkdir()
    source = work / "test.txt"
    source.write_text("test", encoding="utf-8")
    with get_config_path().open("a", encoding="utf-8") as config:
        config.write(f"\noutput_directory = {json.dumps(str(work / '..' / 'out'))}\n")

    mcp = Mcp("--allow", str(work), "--allow-jobs")
    try:
        started = mcp.call("sign_create", paths=[str(source)])
        assert not started["isError"], started
        result = mcp.call(
            "job_status", job_id=started["structuredContent"]["id"], wait_seconds=30
        )
        assert result["structuredContent"]["status"] == "succeeded", result
        assert (outdir / "SHA256SUMS").is_file()
    finally:
        mcp.close()


@pytest.mark.xdist_group("server_paths_rejection_daemon")
@pytest.mark.parametrize(
    ("op", "params", "status", "code"),
    [
        ("info", {"input": "{outside}/a.bam"}, 403, "path_not_allowed"),
        ("info", {"input": "{work}/../outside/a.bam"}, 400, "usage"),
        ("info", {"input": "{work}/escape/a.bam"}, 403, "path_not_allowed"),
        ("info", {"input": "a.bam"}, 400, "usage"),
        # #431: realign reads URLs on the command line; a server would fetch
        # whatever a request names.
        (
            "reads/realign",
            {"input": "http://127.0.0.1:9/x.cram", "outdir": "{work}"},
            400,
            "usage",
        ),
        # Security review of PR #422: Windows opens UNC paths over SMB.
        ("info", {"input": "//attacker/share/a.bam"}, 403, "path_not_allowed"),
        ("info", {"input": "\\\\attacker\\share\\a.bam"}, 403, "path_not_allowed"),
        ("info", {"input": "{work}/a.bam", "bogus": 1}, 400, "usage"),
        ("call/small", {"input": "{work}/a.bam", "threads": "four"}, 400, "usage"),
        # #1117: executable sidecars must remain local-only, even in allowed folders.
        (
            "call/small",
            {
                "caller": "gatk",
                "input": "{work}/a.bam",
                "pair_hmm_neon": "{work}/neon.jar",
            },
            400,
            "usage",
        ),
        # #1131: native CUDA also loads executable code from its local JAR.
        (
            "call/small",
            {
                "caller": "gatk",
                "input": "{work}/a.bam",
                "pair_hmm_cuda": "{work}/cuda.jar",
            },
            400,
            "usage",
        ),
        (
            "lineage/mt",
            {"input": "{work}/a.bam", "haplogrep_path": "/bin/sh"},
            400,
            "usage",
        ),
        # PR #426 review: a region may name a BED file the guard didn't see.
        (
            "reads/extract",
            {"input": "{work}/a.bam", "region": "{outside}/t.bed"},
            403,
            "path_not_allowed",
        ),
        (
            "reads/subset",
            {"input": "{work}/a.bam", "fraction": 0.5, "region": "beds/t.bed"},
            400,
            "usage",
        ),
        # PR #442 review: with no input or outdir it saved into the server's
        # working folder.
        ("dev/fake-data", {}, 400, "usage"),
        # #346: without a primary input or chosen outdir, refuse the working folder.
        ("workflow/run", {}, 400, "usage"),
        (
            "workflow/run",
            {"batch": "{work}/b.csv", "outdir": "{work}"},
            400,
            "usage",
        ),
        ("workflow/batch", {"directory": "{work}"}, 400, "usage"),
        # PR #463 review: "" became None, which the path guard skips.
        ("workflow/batch", {"directory": "{work}", "output": ""}, 400, "usage"),
        (
            "reads/align",
            {"r1": "{outside}/r1.fq", "species": "dog", "outdir": "{work}"},
            403,
            "path_not_allowed",
        ),
        # #351 security review: an unknown format name became part of the
        # template and output paths, so "../" read and wrote outside them.
        (
            "microarray",
            {"input": "{work}/a.bam", "outdir": "{work}", "formats": "../../x"},
            400,
            "usage",
        ),
        # PR #631 review: --svd-prefix names panel files the guard must see.
        (
            "qc/contamination",
            {"input": "{work}/a.bam", "svd_prefix": "{outside}/panel"},
            403,
            "path_not_allowed",
        ),
        (
            "qc/contamination",
            {"input": "{work}/a.bam", "svd_prefix": "{work}/escape/panel"},
            403,
            "path_not_allowed",
        ),
        ("nope", {}, 404, "unknown_op"),
        # PR #422 review: these were 500 "internal" errors, or jobs with
        # values the schema forbids.
        ("call/small", {}, 400, "usage"),
        (
            "lineage/y",
            {"input": "{work}/a.bam", "min_reads": None},
            400,
            "usage",
        ),
    ],
)
def test_requests_are_validated_and_confined_to_allowed_folders(
    _rejection_daemon, op, params, status, code
):
    shared_client, shared_work, shared_outside = _rejection_daemon
    if "escape" in str(params) and not (shared_work / "escape").is_symlink():
        pytest.skip("can't create symlinks here")
    body = {
        k: v.format(work=shared_work, outside=shared_outside)
        if isinstance(v, str)
        else v
        for k, v in params.items()
    }
    got, response = shared_client.request("POST", f"/ops/{op}", body)
    assert (got, response["error"]["code"]) == (status, code)
    assert shared_client.request("GET", "/jobs")[1]["jobs"] == []


@pytest.mark.parametrize(
    "path",
    [
        r"\\attacker\share\a.bam",
        "//attacker/share/a.bam",
        r"\/attacker/share/a.bam",
        r"\\?\UNC\attacker\share\a.bam",
        r"\\?\C:\data\a.bam",
        r"\\.\pipe\a.bam",
        r"\??\UNC\attacker\share\a.bam",
        r"C:\data\..\other\a.bam",
    ],
)
def test_path_guard_refuses_network_paths_without_opening_them(path):
    # Security review of PR #422: on Windows, checking `\\attacker\share\a.bam`
    # resolved it first, which connects to the host and sends the user's NTLM
    # credentials, before the 403.
    flavour = _RecordingFlavour()
    guard = PathGuard([r"C:\data"], pathmod=flavour)
    assert flavour.opened == [r"C:\data"]
    with pytest.raises(RequestError) as refused:
        guard.check_path("input", path)
    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")
    assert flavour.opened == [r"C:\data"]
    guard.check_path("input", "c:/DATA/sub/a.bam")
    assert flavour.opened[-1] == "c:/DATA/sub/a.bam"


@pytest.mark.parametrize(
    ("op", "body"),
    [
        ("reads/merge", {"inputs": [_IN, _IN], "output": "D:evil.bam"}),
        (
            "reads/convert",
            {"to": "fastq", "input": _IN, "r1": "D:evil.fq", "r2": "b.fq"},
        ),
        (
            "reads/convert",
            {"to": "fastq", "input": _IN, "r1": "a.fq", "r2": "D:evil.fq"},
        ),
        (
            "reads/convert",
            {"to": "fastq", "input": _IN, "r1": "a.fq", "r2": "b.fq", "se": "D:e.fq"},
        ),
    ],
    ids=["merge-output", "unalign-r1", "unalign-r2", "unalign-se"],
)
def test_path_guard_refuses_drive_relative_output_names(op, body):
    # Review of PR #442: on Windows `D:evil.bam` names a file in drive D's
    # working folder, outside every allowed root, yet passed as a bare name.
    guard = PathGuard([r"C:\data"], pathmod=_RecordingFlavour())
    request = params_from_json(find(op), {**body, "outdir": r"C:\data"})
    with pytest.raises(RequestError) as refused:
        guard.check(request)
    assert (refused.value.status, refused.value.code) == (400, "usage")
    assert "absolute path" in str(refused.value)
    # The same names without a drive are bare file names, saved in outdir.
    bare = {
        k: v.removeprefix("D:") if isinstance(v, str) else v for k, v in body.items()
    }
    guard.check(params_from_json(find(op), {**bare, "outdir": r"C:\data"}))


@pytest.mark.parametrize(
    ("body", "expected_codes"),
    [
        ({"to": "ubam", "r1": r"C:\other\r1.fq"}, {"path_not_allowed"}),
        (
            {"to": "ubam", "r1": r"C:\data\r1.fq", "r2": r"C:\other\r2.fq"},
            {"path_not_allowed"},
        ),
        (
            {"to": "ubam", "r1": r"C:\data\..\other\r1.fq"},
            {"path_not_allowed", "usage"},
        ),
        ({"to": "ubam", "r1": r"\\host\share\r1.fq"}, {"path_not_allowed"}),
    ],
)
def test_path_guard_refuses_disallowed_ubam_fastq_inputs(body, expected_codes):
    guard = PathGuard([r"C:\data"], pathmod=_RecordingFlavour())
    with pytest.raises(RequestError) as refused:
        request = params_from_json(
            find("reads/convert"), {**body, "outdir": r"C:\data"}
        )
        guard.check(request)
    assert refused.value.code in expected_codes


def test_server_offers_no_ref_command_that_fetches_arbitrary_urls():
    # #346: ref get --url fetches any URL (local-only fields); #2194: ref
    # bootstrap is allowed as a scoped public download and never saves
    # config.toml in server_job mode.
    ref_ops = {name for name in operations() if name.startswith("ref/")}
    assert {
        "ref/index",
        "ref/status",
        "ref/clinvar",
        "ref/bootstrap",
        "ref/get",
    } <= ref_ops
    props = find("ref/get").schema()["properties"]
    assert "url" not in props and "out" not in props


def test_server_does_not_offer_benchmark():
    # #478: dev benchmark downloads any --dataset-url, so it stays local only.
    assert "dev/benchmark" not in operations()


@pytest.mark.parametrize("depth", [-1, float("nan")])
def test_a_negative_or_nan_depth_is_refused(depth):
    # Review of PR #454: --qc-min-depth refused them, the API didn't.
    with pytest.raises(UsageError, match="at least 0"):
        find("call/small").params(input=Path("a.bam"), qc_min_depth=depth)
    if depth == -1:
        with pytest.raises(RequestError):
            params_from_json(
                find("call/small"), {"input": "/a.bam", "qc_min_depth": depth}
            )
    schema = json_schema(find("call/small").params)
    assert schema["properties"]["qc_min_depth"]["minimum"] == 0


def test_ref_check_submission_preserves_sidecar_outdir_with_default_outdir(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.server import job_paths

    fasta = tmp_path / "genomes" / "hs38.fa"
    fasta.parent.mkdir()
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    default_out = tmp_path / "default-output"
    explicit_out = tmp_path / "explicit-output"
    guard = PathGuard([tmp_path])

    verify_sub = job_paths.prepare_submission(
        find("ref/check"),
        {"ref": str(fasta)},
        guard,
        allowed=[str(tmp_path)],
        network="off",
        allow_large_download=False,
        rerun=False,
        default_outdir=str(default_out),
    )
    assert verify_sub.values["outdir"] is None
    assert verify_sub.outdir == str(fasta.parent.resolve())

    count_sidecar = job_paths.prepare_submission(
        find("ref/check"),
        {"ref": str(fasta), "count_ns": True},
        guard,
        allowed=[str(tmp_path)],
        network="off",
        allow_large_download=False,
        rerun=False,
        default_outdir=str(default_out),
    )
    assert count_sidecar.values["outdir"] is None
    assert count_sidecar.outdir == str(fasta.parent.resolve())

    count_explicit = job_paths.prepare_submission(
        find("ref/check"),
        {"ref": str(fasta), "count_ns": True, "outdir": str(explicit_out)},
        guard,
        allowed=[str(tmp_path)],
        network="off",
        allow_large_download=False,
        rerun=False,
        default_outdir=str(default_out),
    )
    assert count_explicit.values["outdir"] == str(explicit_out)
    assert count_explicit.outdir == str(explicit_out.resolve())


def test_ref_index_dense_sa_list_skips_safe_index_destination_check(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.server import job_paths

    fasta = tmp_path / "hs38.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    target = tmp_path / "other.fai"
    target.write_text("chr1\t4\t6\t4\t5\n", encoding="utf-8")
    Path(f"{fasta}.fai").symlink_to(target)
    guard = PathGuard([tmp_path])

    normal = job_paths.prepare_submission(
        find("ref/index"),
        {"ref": str(fasta)},
        guard,
        allowed=[str(tmp_path)],
        network="off",
        allow_large_download=False,
        rerun=False,
        default_outdir=None,
    )
    assert (
        normal.diagnostic is not None
        and normal.diagnostic["code"] == "index_destination_unavailable"
    )

    dense_list = job_paths.prepare_submission(
        find("ref/index"),
        {"ref": str(fasta), "dense_sa": True, "list_files": True},
        guard,
        allowed=[str(tmp_path)],
        network="off",
        allow_large_download=False,
        rerun=False,
        default_outdir=None,
    )
    assert dense_list.diagnostic is None
