"""Focused server_paths regions regressions."""

import contextlib
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.server_helpers import _serve
from tests.server_helpers import work as work
from tests.server_path_cases import _REGION_LISTS, _RecordingFlavour
from wgsextract_cli.core import config
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.server.operation_specs import find_spec as find
from wgsextract_cli.server.path_guard import PathGuard, RequestError, params_from_json


@pytest.fixture(scope="module")
def _regions_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Any, Path]]:
    """Module-scoped native ``wgsextractd`` shared across refused-region checks."""
    shared_root = tmp_path_factory.mktemp("server_paths_regions_daemon")
    shared_config = shared_root / "config.toml"
    shared_config.write_text("", encoding="utf-8")
    with contextlib.ExitStack() as stack:
        with config.scoped_config(shared_config):
            server = stack.enter_context(_serve(shared_root, [shared_root]))
        yield server, shared_root


@contextlib.contextmanager
def _daemon_case(daemon: tuple[Any, Path]) -> Iterator[tuple[Any, Path]]:
    server, shared_root = daemon
    case_dir = shared_root / f"case_{uuid4().hex}"
    with contextlib.ExitStack() as stack:
        case_dir.mkdir()

        def _cleanup() -> None:
            try:
                shutil.rmtree(case_dir)
            except FileNotFoundError:
                pass

        stack.callback(_cleanup)
        yield server, case_dir


@pytest.mark.parametrize(
    ("op", "extra"),
    [("call/small", {"caller": caller}) for caller in ("freebayes", "clair3", "gatk")]
    + [(op, {}) for op in ("call/sv", "call/cnv", "call/all")],
)
@pytest.mark.parametrize("filename", ["outside.bed", "outside with spaces, commas.bed"])
def test_caller_region_beds_cannot_escape_serve_allow(tmp_path, op, extra, filename):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / filename
    outside.write_text("chr20\t0\t100\n", encoding="utf-8")
    with pytest.raises(RequestError) as refused:
        PathGuard([allowed]).check(
            params_from_json(
                find(op),
                {"input": str(allowed / "s.bam"), "region": str(outside), **extra},
            )
        )
    assert refused.value.code == "path_not_allowed"
    inside = allowed / filename
    inside.write_text("chr20\t0\t100\n", encoding="utf-8")
    PathGuard([allowed]).check(
        params_from_json(
            find(op), {"input": str(allowed / "s.bam"), "region": str(inside), **extra}
        )
    )


def test_path_guard_refuses_file_operands_in_expressions():
    # PR #452 review: bcftools reads `@FILE` in an expression, past the guard.
    guard = PathGuard([r"C:\data"], pathmod=_RecordingFlavour())
    # Keep this expression test independent of the host's output-path flavour.
    allowed = {
        "vcf_input": r"C:\data\in.vcf.gz",
        "outdir": r"C:\data\wgse",
        "expr": "QUAL>30",
    }
    guard.check(params_from_json(find("vcf/filter"), allowed))
    for expr in ("ID=@/outside/ids.txt", r"ID!=@\\host\share\ids"):
        with pytest.raises(RequestError, match="@FILE") as refused:
            guard.check(params_from_json(find("vcf/filter"), {**allowed, "expr": expr}))
        assert refused.value.code == "path_not_allowed"


@pytest.mark.parametrize(("op", "extra", "sep"), _REGION_LISTS)
def test_path_guard_checks_every_file_in_a_region_list(
    op, extra, sep, tmp_path, monkeypatch
):
    # Review of PR #454: DeepVariant reads every whitespace-separated BED file
    # in its region, and Parabricks every comma-separated one, but the guard
    # checked the region as one path: an allowed BED hid an outside file, and
    # a bare name after a region read the server's working folder.
    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    for folder in (allowed, outside):
        folder.mkdir()
        (folder / "a.bed").write_text("chr1\t0\t9\n", encoding="utf-8")
    monkeypatch.chdir(outside)
    guard = PathGuard([allowed])
    body = {"input": str(allowed / "a.bam"), "outdir": str(allowed), **extra}
    inside = str(allowed / "a.bed")
    for region in (f"{inside}{sep}chr1", f"chr1:1-9{sep}chr2"):
        guard.check(params_from_json(find(op), {**body, "region": region}))
    for region, code in (
        (f"{inside}{sep}{outside / 'a.bed'}", "path_not_allowed"),
        (f"chr1{sep}a.bed", "usage"),
    ):
        with pytest.raises(RequestError) as refused:
            guard.check(params_from_json(find(op), {**body, "region": region}))
        assert refused.value.code == code, region


@pytest.mark.parametrize(
    ("extra", "name"), [({}, "panel,2026"), ({"gpu": True}, "panel files")]
)
def test_path_guard_splits_a_region_list_as_its_backend_does(extra, name, tmp_path):
    # Review of PR #454: a folder name with the other backend's delimiter is
    # one allowed path, not a refused fragment.
    bed = tmp_path / name / "targets.bed"
    bed.parent.mkdir()
    bed.write_text("chr1\t0\t9\n", encoding="utf-8")
    body = {"input": str(tmp_path / "a.bam"), "outdir": str(tmp_path), **extra}
    PathGuard([tmp_path]).check(
        params_from_json(
            find("call/small"), {"caller": "deepvariant", **body, "region": str(bed)}
        )
    )


@pytest.mark.parametrize(
    ("extra", "region"),
    [
        ({}, r"C:\data\a.bed D:\evil.bed"),
        ({"gpu": True}, r"C:\data\a.bed,D:evil.bed"),
        ({}, "chr1 D:evil.bed"),
        ({}, "D:evil.bed"),
        ({}, r"chr1 \\host\share\evil.bed"),
        ({}, r"C:\data\a.bed sub\evil.bed"),
    ],
)
def test_path_guard_checks_every_windows_file_in_a_region_list(extra, region):
    guard = PathGuard([r"C:\data"], pathmod=_RecordingFlavour())
    body = {"input": r"C:\data\a.bam", "outdir": r"C:\data", **extra}
    with pytest.raises(RequestError) as refused:
        guard.check(
            params_from_json(
                find("call/small"), {"caller": "deepvariant", **body, "region": region}
            )
        )
    assert refused.value.code in ("usage", "path_not_allowed")


@pytest.mark.parametrize(
    "region", [r"C:\data\a.bed chr1", "X:1-100", "1:1-100 Y:5,000-", "X"]
)
def test_path_guard_reads_a_windows_interval_as_a_region(region):
    # Review of PR #454: on Windows "X:1-100" has a drive, so it was refused
    # as a drive-relative path.
    guard = PathGuard([r"C:\data"], pathmod=_RecordingFlavour())
    body = {"input": r"C:\data\a.bam", "outdir": r"C:\data"}
    guard.check(
        params_from_json(
            find("call/small"), {"caller": "deepvariant", **body, "region": region}
        )
    )


@pytest.mark.parametrize("op", ["call/sv", "call/cnv", "call/all"])
def test_1250_windows_path_guard_accepts_structural_region_lists(op):
    guard = PathGuard([r"C:\data"], pathmod=_RecordingFlavour())
    body = {"input": r"C:\data\a.bam", "outdir": r"C:\data"}
    guard.check(params_from_json(find(op), {**body, "region": "1:1-1,000, X:-300"}))


def test_cold_preflight_keeps_the_worker_while_domain_imports_are_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Hold the first domain import until the daemon sends the request. If the
    # handshake waits on imports, the daemon discards the worker at 15 s and
    # starts a second cold interpreter with only half the request budget left.
    (tmp_path / "sitecustomize.py").write_text(
        """
import sys
from pathlib import Path

class ColdStart:
    def find_spec(self, fullname, path, target=None):
        if fullname == "wgsextract_cli.api" and sys.stdin.buffer.peek(1):
            print("Loading test modules", flush=True)
            mode = "serve" if "--serve" in sys.argv else "one-shot"
            Path(__file__).with_suffix(".mode").write_text(mode, encoding="utf-8")

if "wgsextract_cli.server.plan_helper" in sys.orig_argv:
    sys.meta_path.insert(0, ColdStart())
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    body = {
        "input": str(tmp_path / "a.bam"),
        "region": "chr1,-U/x/leak.bam",
        "haplotag": True,
    }
    with _serve(tmp_path, [tmp_path]) as client:
        status, response = client.request("POST", "/ops/call/phase", body)
        assert (status, response["error"]["code"]) == (400, "usage")
        assert client.request("GET", "/jobs")[1]["jobs"] == []
    assert (tmp_path / "sitecustomize.mode").read_text(encoding="utf-8") == "serve"


def test_preflight_import_failure_reaches_the_user_without_restarting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sitecustomize.py").write_text(
        """
import os
import sys
from pathlib import Path

class BrokenImport:
    def find_spec(self, fullname, path, target=None):
        if fullname == "wgsextract_cli.api" and sys.stdin.buffer.peek(1):
            Path(__file__).with_name(f"request-{os.getpid()}").touch()
            print("Loading test modules", flush=True)
            raise ModuleNotFoundError("missing test dependency " + "x" * 512)

if "wgsextract_cli.server.plan_helper" in sys.orig_argv:
    sys.meta_path.insert(0, BrokenImport())
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    with _serve(tmp_path, [tmp_path]) as client:
        for _ in range(2):
            status, response = client.request(
                "POST", "/estimate", {"op": "vcf/index", "params": {}}
            )
            assert (status, response["error"]["code"]) == (
                503,
                "preflight_unavailable",
            )
            message = response["error"]["message"]
            assert "ModuleNotFoundError: missing test dependency" in message
            assert len(message) <= 256
            assert "Traceback" not in message
        assert client.request("GET", "/jobs")[1]["jobs"] == []
    # Each request gets one diagnostic, not an EOF retry or a one-shot fallback.
    assert len(list(tmp_path.glob("request-*"))) == 2


@pytest.mark.xdist_group("server_paths_regions_daemon")
@pytest.mark.parametrize(
    "region", ["chr1,-U/x/leak.bam", "-o/x/leak.bam", "chr1 --output=/x/leak.bam"]
)
def test_a_region_item_that_looks_like_an_option_is_refused(_regions_daemon, region):
    # #351 phase 2 security review: call phase --haplotag passed each region
    # item to `samtools view`, so `-U/any/file` wrote outside the allowed
    # folders, on the CLI too.
    with _daemon_case(_regions_daemon) as (client, case_work):
        with pytest.raises(UsageError, match="isn't a region"):
            find("call/phase").params(
                input=case_work / "a.bam", region=region, haplotag=True
            )
        body = {"input": str(case_work / "a.bam"), "region": region, "haplotag": True}
        status, response = client.request("POST", "/ops/call/phase", body)
        assert (status, response["error"]["code"]) == (400, "usage")
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@pytest.mark.parametrize(
    ("gpu", "accepted", "refused"),
    [
        (False, "/d/panel,-v2/t.bed", "/d/panel -old/t.bed"),
        (True, "/d/panel -old/t.bed", "/d/panel,-v2/t.bed"),
    ],
)
def test_region_items_are_split_as_the_backend_splits_them(
    work, gpu, accepted, refused
):
    # Review of #486: every region was split on commas and spaces, refusing
    # BED paths DeepVariant (spaces) or Parabricks (commas) reads as one item.
    op = find("call/small")
    assert (
        op.params(
            caller="deepvariant", input=work / "a.bam", region=accepted, gpu=gpu
        ).region
        == accepted
    )
    with pytest.raises(UsageError, match="isn't a region"):
        op.params(caller="deepvariant", input=work / "a.bam", region=refused, gpu=gpu)
