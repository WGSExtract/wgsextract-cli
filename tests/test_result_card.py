"""Shareable result cards written by --card (<name>.card.html)."""

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import sys
import threading
import time as _real_time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from tests import smoke_utils
from tests.fakes.in_process_cli import run_cli_in_process
from tests.home_isolation import state_directory_setting
from tests.server_helpers import Mcp, _serve, ensure_wgsextractd_binary
from tests.tool_version_cache import install_tool_version_cache
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import __version__
from wgsextract_cli.cli.dispatch import dispatch_command
from wgsextract_cli.core import file_lock, read_scope, result_card, results
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import WGSExtractError, run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_tool_version_cache(monkeypatch)
    yield


def _build_tiny_bam_fixture(root: Path) -> None:
    """Create a tiny real indexed GRCh38-like BAM+FASTA with chr1 and chrM reads."""
    ref = root / "fake_ref.fa"
    bam = root / "fake.bam"
    chr1_len = 1000
    chrm_len = 16569
    ref.write_text(
        f">chr1\n{'ACGT' * (chr1_len // 4)}\n>chrM\n{'ACGT' * (chrm_len // 4)}A\n",
        encoding="utf-8",
    )
    if _pysam is not None:
        _pysam.faidx(str(ref))
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [
                {"SN": "chr1", "LN": chr1_len},
                {"SN": "chrM", "LN": chrm_len},
            ],
            "RG": [{"ID": "rg1", "SM": "fake", "PL": "ILLUMINA"}],
        }
        read_seq = "ACGT" * 25
        qual = _pysam.qualitystring_to_array("I" * len(read_seq))
        with _pysam.AlignmentFile(str(bam), "wb", header=header) as out:
            for ref_id, name_prefix in ((0, "r_chr1"), (1, "r_chrM")):
                for idx, pos in enumerate((100, 300)):
                    seg = _pysam.AlignedSegment(out.header)
                    seg.query_name = f"{name_prefix}_{idx}"
                    seg.query_sequence = read_seq
                    seg.flag = 0x1 | 0x2 | (0x40 if idx == 0 else 0x80)
                    seg.reference_id = ref_id
                    seg.reference_start = pos
                    seg.mapping_quality = 60
                    seg.cigar = [(0, len(read_seq))]
                    seg.next_reference_id = ref_id
                    seg.next_reference_start = 300 if idx == 0 else 100
                    seg.template_length = 300 if idx == 0 else -300
                    seg.query_qualities = qual
                    seg.set_tag("RG", "rg1")
                    out.write(seg)
        _pysam.index(str(bam))
        return
    run_command(["samtools", "faidx", str(ref)])
    read_seq = "ACGT" * 25
    qual = "I" * len(read_seq)
    sam = root / "fake.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n"
        f"@SQ\tSN:chr1\tLN:{chr1_len}\n"
        f"@SQ\tSN:chrM\tLN:{chrm_len}\n"
        "@RG\tID:rg1\tSM:fake\tPL:ILLUMINA\n"
        f"r_chr1_0\t67\tchr1\t101\t60\t100M\t=\t301\t300\t{read_seq}\t{qual}\tRG:Z:rg1\n"
        f"r_chr1_1\t131\tchr1\t301\t60\t100M\t=\t101\t-300\t{read_seq}\t{qual}\tRG:Z:rg1\n"
        f"r_chrM_0\t67\tchrM\t101\t60\t100M\t=\t301\t300\t{read_seq}\t{qual}\tRG:Z:rg1\n"
        f"r_chrM_1\t131\tchrM\t301\t60\t100M\t=\t101\t-300\t{read_seq}\t{qual}\tRG:Z:rg1\n",
        encoding="utf-8",
    )
    run_command(["samtools", "view", "-b", "-o", str(bam), str(sam)])
    sam.unlink()
    run_command(["samtools", "index", str(bam)])


@pytest.fixture(scope="session")
def sample_bam_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Session-local xdist-shared read-only indexed BAM+FASTA for card tests."""
    if not shutil.which("samtools"):
        pytest.skip("samtools not found in PATH")
    cache_root = shared_basetemp_cache(tmp_path_factory, "result-card-bam")
    slot = cache_root / "v1"
    required = ("fake.bam", "fake.bam.bai", "fake_ref.fa", "fake_ref.fa.fai")
    if (slot / "complete").is_file() and all((slot / n).is_file() for n in required):
        return slot
    cache_root.mkdir(parents=True, exist_ok=True)
    with build_lock(str(slot) + ".lock"):
        if not (
            (slot / "complete").is_file()
            and all((slot / n).is_file() for n in required)
        ):
            staging = cache_root / f"v1.{os.getpid()}.staging"
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir(parents=True)
            try:
                _build_tiny_bam_fixture(staging)
                (staging / "complete").touch()
                if slot.exists():
                    shutil.rmtree(slot)
                staging.replace(slot)
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise
    return slot


@pytest.fixture(scope="session")
def _shared_daemon_bin(tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    """Share one compiled wgsextractd binary across xdist workers in this run."""
    if os.environ.get("WGSE_DAEMON_BIN") or os.environ.get("WGSEXTRACTD_BIN"):
        return None
    cache_root = shared_basetemp_cache(tmp_path_factory, "result-card-daemon")
    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    dest = cache_root / binary_name
    if (cache_root / "complete").is_file() and dest.is_file():
        return dest
    cache_root.mkdir(parents=True, exist_ok=True)
    with build_lock(str(dest) + ".lock"):
        if not ((cache_root / "complete").is_file() and dest.is_file()):
            built = ensure_wgsextractd_binary()
            staging = cache_root / f"{binary_name}.{os.getpid()}.staging"
            shutil.copy2(built, staging)
            staging.replace(dest)
            (cache_root / "complete").touch()
    return dest


def run_cli(args: list[str]) -> tuple[int, str, str]:
    return run_cli_in_process(args)


VALIDATOR = Draft202012Validator(results.load_schema())


def dispatch(func, outdir: Path, **extra) -> int:
    args = argparse.Namespace(
        func=func, command="test", _command="test cmd", outdir=str(outdir), **extra
    )
    try:
        dispatch_command(args, set())
    except SystemExit as e:
        return int(e.code or 0)
    return 0


def assert_self_contained(html: str) -> None:
    """Opens offline and in a sandboxed frame: no scripts, nothing fetched."""
    assert "<script" not in html.lower()
    passive_links = re.sub(
        r'<a data-diagnostic-doc href="https://wgse\.bio/wgsextract-cli/docs/error-codes\.html#[a-z0-9_]+"'
        r' target="_blank" rel="noopener noreferrer">[^<]+</a>',
        "",
        html,
    )
    assert not re.search(r"\b(src|href)\s*=", passive_links, re.I)
    assert "@import" not in html and "url(" not in html


def test_card_shows_result_and_provenance_beside_the_manifest(tmp_path):
    outdir, data = tmp_path / "out", tmp_path / "private" / "folder"
    outdir.mkdir()
    data.mkdir(parents=True)
    source = data / "sample.bam"
    source.write_bytes(b"reads")
    output = outdir / "sample_snps.vcf.gz"

    def command(args):
        result = results.current_result()
        result.add_input(source)
        output.write_bytes(b"data")
        result.add_output(output, "snps")
        result.add_metrics(variants=1234)
        results.warn("low_coverage", f"Low coverage in {source}.")
        results.human_output(f"Wrote {output}\nVariants: 1234")

    assert dispatch(command, outdir, card=True) == 0
    card = outdir / "sample_snps.vcf.card.html"
    html = card.read_text(encoding="utf-8")
    assert_self_contained(html)
    assert "test cmd" in html and "Completed" in html
    assert f"WGS Extract</th><td>{__version__}" in html
    assert "sample.bam" in html and "Variants: 1234" in html
    assert "low_coverage" in html and "1,234" in html
    assert 'error-codes.html#low_coverage"' in html
    # Shareable: files by name only; the manifest beside it has the paths.
    assert str(data) not in html and str(outdir) not in html
    assert "sample_snps.vcf.manifest.json" in html

    manifest = json.loads(
        (outdir / "manifests" / "sample_snps.vcf.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert not list(VALIDATOR.iter_errors(manifest))
    roles = {Path(o["path"]).name: o["role"] for o in manifest["outputs"]}
    assert roles == {"sample_snps.vcf.gz": "snps", card.name: "result_card"}
    (record,) = [o for o in manifest["outputs"] if o["role"] == "result_card"]
    assert record["exists"] and record["size_bytes"] == card.stat().st_size
    # Source fingerprint is shown, abbreviated.
    fingerprint = manifest["inputs"][0]["fingerprint"].removeprefix("wgse-fp1:")
    assert fingerprint[:12] in html


def test_failed_attempt_card_shows_the_error_and_keeps_the_manifest_name(tmp_path):
    """PR #1143 review: the card, registered as an output, became the name the
    failed attempt's manifest took (s.vcf.failed.card.html.manifest.json), so
    the card named a manifest that didn't exist."""

    def command(args):
        results.current_result().expect_output(tmp_path / "s.vcf.gz")
        raise WGSExtractError("Bad <b>input</b> & more.")

    assert dispatch(command, tmp_path, card=True) == 1
    manifest = tmp_path / "manifests" / "s.vcf.failed.manifest.json"
    card = tmp_path / "s.vcf.failed.card.html"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["manifests", card.name]
    assert manifest.is_file()
    html = card.read_text(encoding="utf-8")
    assert "Failed" in html and manifest.name in html
    assert "Bad &lt;b&gt;input&lt;/b&gt; &amp; more." in html
    assert "<b>input</b>" not in html
    document = json.loads(manifest.read_text(encoding="utf-8"))
    assert [o["role"] for o in document["outputs"]] == ["result_card"]


def test_directory_output_keeps_its_manifest_name(tmp_path):
    """PR #1143 review: with only a directory output, the card became the
    manifest's namesake."""
    folder = tmp_path / "vep"

    def command(args):
        folder.mkdir()
        (folder / "a.txt").write_text("x", encoding="utf-8")
        results.current_result().add_output(folder, "cache")

    assert dispatch(command, tmp_path, card=True) == 0
    assert (folder / "vep.card.html").is_file()
    document = json.loads(
        (folder / "manifests" / "vep.manifest.json").read_text(encoding="utf-8")
    )
    assert {o["role"] for o in document["outputs"]} == {"cache", "result_card"}
    assert not list(folder.glob("*.card.html.manifest.json"))


def test_an_output_folder_named_manifests_keeps_its_card_inside(tmp_path):
    """Review of the manifests/ move: with --outdir proj/manifests the card
    went to proj/, outside the folder the user chose."""
    outdir = tmp_path / "proj" / "manifests"
    outdir.mkdir(parents=True)
    output = outdir / "s.vcf.gz"

    def command(args):
        output.write_bytes(b"data")
        results.current_result().add_output(output, "snps")

    assert dispatch(command, outdir, card=True) == 0
    assert sorted(p.name for p in (tmp_path / "proj").iterdir()) == ["manifests"]
    assert (outdir / "s.vcf.card.html").is_file()
    assert (outdir / "manifests" / "s.vcf.manifest.json").is_file()


def test_report_without_a_sample_writes_nothing(tmp_path):
    """PR #1143 review: the app passes --card to every run; a report about no
    sample (`ref status`) must not leave a card or manifest in the output
    folder."""

    def command(args):
        results.human_output("Reference library: 3 genomes")

    args = argparse.Namespace(
        func=command,
        command="ref",
        _command="ref status",
        outdir=str(tmp_path),
        card=True,
    )
    dispatch_command(args, set())
    assert list(tmp_path.iterdir()) == []


def test_card_hides_other_folders_and_url_secrets(tmp_path):
    """PR #1143 review: folders other than the run's own files (the reference
    library, a temp folder, a path in a metric) and URL query strings reached
    the shared card."""
    library = tmp_path / "private" / "reflib"
    library.mkdir(parents=True)
    other = tmp_path / "private" / "scratch" / "x.tmp"
    other.parent.mkdir()
    other.write_text("x", encoding="utf-8")
    output = tmp_path / "out.txt"

    def command(args):
        result = results.current_result()
        output.write_text("x", encoding="utf-8")
        result.add_output(output, "out")
        result.add_metrics(table=str(other))
        results.human_output(
            f"Library {library}\nScratch {other}\nFrom https://example.org/a.bam?token=s3cret"
        )

    assert dispatch(command, tmp_path, card=True, reflib=str(library)) == 0
    html = (tmp_path / "out.txt.card.html").read_text(encoding="utf-8")
    assert str(tmp_path / "private") not in html
    assert "Library reflib" in html and "Scratch x.tmp" in html
    assert "s3cret" not in html


def test_runs_without_card_write_no_card(tmp_path):
    def command(args):
        (tmp_path / "x.txt").write_text("x", encoding="utf-8")
        results.current_result().add_output(tmp_path / "x.txt", "out")

    assert dispatch(command, tmp_path) == 0
    assert not list(tmp_path.glob("*.card.html"))


def test_settings_commands_write_no_card_even_when_asked(tmp_path):
    """result_card = true in config.toml must not litter the output folder
    with a card for every `config` or `help` run."""

    def command(args):
        results.human_output("setting = value")

    for name in ("config", "help"):
        args = argparse.Namespace(
            func=command, command=name, _command=name, outdir=str(tmp_path), card=True
        )
        dispatch_command(args, set())
    assert list(tmp_path.iterdir()) == []


def test_cli_report_only_info_gets_a_card_and_manifest(tmp_path, sample_bam_dir):
    """`info` writes no manifest of its own; with --card it gets both, named
    after the input, so the card's full-path record sits beside it."""
    rc, stdout, stderr = run_cli(
        [
            "inspect",
            "--input",
            str(sample_bam_dir / "fake.bam"),
            "--ref",
            str(sample_bam_dir / "fake_ref.fa"),
            "--outdir",
            str(tmp_path),
            "--card",
        ]
    )
    assert rc == 0, stderr
    html = (tmp_path / "fake.bam_inspect.card.html").read_text(encoding="utf-8")
    assert_self_contained(html)
    # The printed summary is on the card, and so is the tool that made it.
    first_line = stdout.strip().splitlines()[0]
    assert first_line.split()[0] in html
    assert "samtools" in html and str(sample_bam_dir) not in html
    manifest = json.loads(
        (tmp_path / "manifests" / "fake.bam_inspect.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert [o["role"] for o in manifest["outputs"]] == ["result_card"]


def test_cli_result_card_setting_and_no_card_override(tmp_path, sample_bam_dir):
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path) + "result_card = true\n",
        encoding="utf-8",
    )
    base = ["--config", str(config), "reads", "extract", "--region", "mt", "--input"]
    base += [
        str(sample_bam_dir / "fake.bam"),
        "--ref",
        str(sample_bam_dir / "fake_ref.fa"),
    ]

    rc, _, stderr = smoke_utils.run_cli(
        [*base, "--outdir", str(tmp_path / "on")], timeout=120
    )
    assert rc == 0, stderr
    assert (tmp_path / "on" / "fake_mtDNA.bam.card.html").is_file()

    rc, _, stderr = smoke_utils.run_cli(
        [*base, "--outdir", str(tmp_path / "off"), "--no-card"], timeout=120
    )
    assert rc == 0, stderr
    assert not list((tmp_path / "off").glob("*.card.html"))


def test_serve_jobs_write_a_card_when_the_request_asks(
    tmp_path, sample_bam_dir, _shared_daemon_bin, monkeypatch
):
    """The desktop app runs Detailed Coverage as a `wgsextract serve` job,
    which skips CLI dispatch, and asks for a card per job (`?card=1`): only
    that job gets one, and a rerun asks again; `?card=0` overrides
    `serve --card`."""
    if _shared_daemon_bin is not None:
        monkeypatch.setenv("WGSE_DAEMON_BIN", str(_shared_daemon_bin))
    ensure_wgsextractd_binary()
    work, other, other2 = tmp_path / "work", tmp_path / "other", tmp_path / "other2"
    work.mkdir()
    other.mkdir()
    other2.mkdir()
    card = work / "fake.bam_inspect.card.html"

    def run_default_server():
        with _serve(tmp_path, [work, other, sample_bam_dir], max_jobs=2) as client:
            plain_params = {
                "input": str(sample_bam_dir / "fake.bam"),
                "outdir": str(other),
            }
            card_params = {
                "input": str(sample_bam_dir / "fake.bam"),
                "outdir": str(work),
            }
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as inner:
                plain_fut = inner.submit(
                    client.request, "POST", "/ops/inspect?wait=120", plain_params
                )
                card_fut = inner.submit(
                    client.request, "POST", "/ops/inspect?wait=120&card=1", card_params
                )
                status, plain = plain_fut.result()
                assert (status, plain["status"]) == (200, "succeeded"), plain
                assert not list(other.glob("*.card.html"))
                status, job = card_fut.result()
                assert (status, job["status"]) == (200, "succeeded"), job
            card.unlink()
            _, rerun = client.request("POST", f"/jobs/{job['id']}/rerun")
            client.events(rerun["id"])
            return job

    def run_card_default_server():
        with _serve(tmp_path / "s2", [other2, sample_bam_dir], card=True) as client:
            params = {
                "input": str(sample_bam_dir / "fake.bam"),
                "outdir": str(other2),
            }
            return client.request("POST", "/ops/inspect?wait=120&card=0", params)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        default_fut = pool.submit(run_default_server)
        override_fut = pool.submit(run_card_default_server)
        job = default_fut.result()
        override_status, override_job = override_fut.result()

    roles = {o["path"]: o["role"] for o in job["result"]["outputs"]}
    assert roles == {str(card): "result_card"}
    html = card.read_text(encoding="utf-8")
    assert_self_contained(html)
    assert "Avg Read Length" in html and str(sample_bam_dir) not in html

    assert (override_status, override_job["status"]) == (200, "succeeded"), override_job
    assert not list(other2.glob("*.card.html"))


def test_cli_info_without_outdir_puts_its_card_in_the_default_wgse_folder(
    tmp_path, sample_bam_dir
):
    """The desktop app runs `info --card` without --outdir; the card was
    skipped ("this run has no output folder") instead of going where outputs
    go by default, wgse/ beside the input."""
    lab = tmp_path / "lab"
    lab.mkdir()
    for name in ("fake.bam", "fake.bam.bai"):
        shutil.copy2(sample_bam_dir / name, lab / name)
    rc, _, stderr = run_cli(["inspect", "--input", str(lab / "fake.bam"), "--card"])
    assert rc == 0, stderr
    assert "No result card written" not in stderr
    card = lab / "WGSEv6" / "reports" / "fake.bam_inspect.card.html"
    assert "Avg Read Length" in card.read_text(encoding="utf-8")
    manifest = json.loads(
        (lab / "WGSEv6" / "manifests" / "fake.bam_inspect.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert [o["path"] for o in manifest["outputs"]] == [str(card)]


def test_analyze_does_not_take_its_steps_cards(tmp_path):
    """PR #1143 review: analyze copied each step's result_card into its own
    outputs, so the app showed a step's card instead of the analyze card."""
    from wgsextract_cli.commands.workflow._workflows import record_step_result

    step = tmp_path / "step.json"
    step.write_text(
        json.dumps(
            {
                "command": "reads extract",
                "outputs": [
                    {"path": str(tmp_path / "s_mtDNA.bam"), "role": "mt_bam"},
                    {
                        "path": str(tmp_path / "s_mtDNA.bam.card.html"),
                        "role": "result_card",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    result = results.CommandResult(command="analyze")
    with results.collecting(result):
        record_step_result(step)
    assert [o.role for o in result.outputs] == ["mt_bam"]


def test_concurrent_runs_never_pair_a_card_with_another_runs_manifest(
    tmp_path, monkeypatch
):
    """PR #1143 review: concurrent `info` calls on one sample write the same
    card and manifest; interleaved, the card described another run."""
    fast_time = SimpleNamespace(
        monotonic=_real_time.monotonic,
        time=_real_time.time,
        sleep=lambda seconds: _real_time.sleep(min(seconds, 0.001)),
    )
    monkeypatch.setattr(file_lock, "time", fast_time)
    card = tmp_path / "s_info.card.html"
    barrier = threading.Barrier(2)

    def run(command: str) -> None:
        result = results.CommandResult(command=command)
        result.set_manifest_stem(tmp_path / "s_info")
        barrier.wait()
        result_card.publish(result, card)

    for _ in range(10):
        threads = [
            threading.Thread(target=run, args=(c,)) for c in ("info a", "info b")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        manifest = json.loads(
            (tmp_path / "manifests" / "s_info.manifest.json").read_text(
                encoding="utf-8"
            )
        )
        assert f"<code>{manifest['command']}</code>" in card.read_text(encoding="utf-8")


def test_server_job_card_stays_inside_the_allowed_folders(tmp_path):
    """PR #1143 review: a server job's card went to a configured output folder
    outside the folders `serve --allow` names."""
    allowed, outside = tmp_path / "data", tmp_path / "outside"
    allowed.mkdir()
    (allowed / "s.bam").write_bytes(b"x")
    result = results.CommandResult(command="inspect")
    result.add_input(allowed / "s.bam")
    with read_scope.limited_to(lambda p: Path(p).is_relative_to(allowed)):
        assert result_card.card_path(result, outside) is None
        assert result.manifest_path() is None
        assert (
            result_card.card_path(result, allowed / "WGSEv6")
            == allowed / "WGSEv6" / "reports" / "s.bam_inspect.card.html"
        )


def test_read_only_mcp_with_card_still_saves_nothing(
    tmp_path, sample_bam_dir, _shared_daemon_bin, monkeypatch
):
    """PR #1143 review: `serve --mcp --card` without --allow-jobs promised to
    save nothing but wrote an `info` card and manifest."""
    if _shared_daemon_bin is not None:
        monkeypatch.setenv("WGSE_DAEMON_BIN", str(_shared_daemon_bin))
    data = tmp_path / "data"
    data.mkdir()
    for name in ("fake.bam", "fake.bam.bai"):
        shutil.copy2(sample_bam_dir / name, data / name)
    mcp = Mcp("--card", "--allow", str(data))
    assert mcp.call("inspect", input=str(data / "fake.bam"))["isError"] is False
    assert mcp.close() == 0
    assert sorted(p.name for p in data.rglob("*")) == ["fake.bam", "fake.bam.bai"]


def test_cli_card_never_replaces_the_run_log(tmp_path, sample_bam_dir):
    """PR #1143 review: a --log-file named like the card was replaced by the
    card while the run still wrote to it."""
    log = tmp_path / "fake.bam_inspect.card.html"
    rc, _, stderr = run_cli(
        [
            "inspect",
            "--input",
            str(sample_bam_dir / "fake.bam"),
            "--outdir",
            str(tmp_path),
            "--log-file",
            str(log),
            "--card",
        ]
    )
    assert rc == 0, stderr
    assert "<!doctype html>" not in log.read_text(encoding="utf-8")
    assert "Could not write the result card" in stderr


def test_card_hides_missing_relative_inputs_and_url_layout(tmp_path, monkeypatch):
    """PR #1143 review: a missing input's folder (relative or outside home)
    and a remote input's host and folders reached the shared card."""
    monkeypatch.chdir(tmp_path)
    missing = "lab/run7/sample.bam"

    def command(args):
        results.current_result().expect_output(tmp_path / "out.vcf.gz")
        results.human_output(
            "From https://host.example/project/patient/remote.bam?sig=1."
        )
        raise WGSExtractError(
            f"Input file not found: {missing} (/srv/secret/lab/other.bam)"
        )

    assert (
        dispatch(
            command, tmp_path, card=True, input=missing, ref="/srv/secret/lab/other.bam"
        )
        == 1
    )
    html = (tmp_path / "out.vcf.failed.card.html").read_text(encoding="utf-8")
    assert "Input file not found: sample.bam (other.bam)" in html
    assert "From remote.bam." in html
    for leak in ("run7", "/srv/secret", "host.example", "patient", "sig=1"):
        assert leak not in html, leak


def test_bam_and_cram_of_one_sample_get_cards_of_their_own(tmp_path):
    """PR #1143 review: `info` cards for s.bam and s.cram shared one name."""
    names = []
    for name in ("s.bam", "s.cram"):
        (tmp_path / name).write_bytes(b"x")
        result = results.CommandResult(command="inspect")
        result.add_input(tmp_path / name)
        card = result_card.card_path(result, tmp_path / "WGSEv6")
        assert card is not None
        names.append(card.name)
    assert names == ["s.bam_inspect.card.html", "s.cram_inspect.card.html"]


def test_cli_status_runs_write_no_card(tmp_path, sample_bam_dir):
    """PR #1143 review: `qc coverage --status` promises to write
    nothing, but --card wrote a card and manifest."""
    outdir = tmp_path / "out"
    run_cli(
        [
            "qc",
            "coverage",
            "--status",
            "--input",
            str(sample_bam_dir / "fake.bam"),
            "--outdir",
            str(outdir),
            "--card",
        ]
    )
    assert not outdir.exists() or not list(outdir.iterdir())


def test_cli_missing_input_still_gets_a_failed_card(tmp_path):
    """PR #1143 review: a failed run on a missing input wrote no card, since
    the input was never recorded."""
    outdir = tmp_path / "results"
    rc, _, _ = run_cli(
        [
            "inspect",
            "--input",
            str(tmp_path / "missing.bam"),
            "--outdir",
            str(outdir),
            "--card",
        ]
    )
    assert rc != 0
    html = (outdir / "missing.bam_inspect.card.html").read_text(encoding="utf-8")
    assert "Failed" in html and str(tmp_path) not in html


def test_lineage_cards_include_public_tree_links():
    y_result = results.CommandResult(command="lineage y", status="ok")
    y_result.add_metrics(haplogroup="R-M269", haplogroup_marker="M269")
    y_html = result_card.render_card(y_result)
    assert 'data-lineage-link href="https://www.yfull.com/tree/R-M269/"' in y_html
    assert (
        'data-lineage-link href="https://hras.yseq.net/?dna_type=y&amp;hg=R-M269"'
        in y_html
    )
    assert (
        'data-lineage-link href="https://discover.familytreedna.com/y-dna/M269/classic"'
        in y_html
    )

    mt_result = results.CommandResult(command="lineage mt", status="ok")
    mt_result.add_metrics(haplogroup="H1a+152")
    mt_html = result_card.render_card(mt_result)
    assert 'data-lineage-link href="https://www.phylotree.org/tree/R0.htm"' in mt_html
    assert (
        'data-lineage-link href="https://hras.yseq.net/?dna_type=mt&amp;hg=H1a%2B152"'
        in mt_html
    )
    assert (
        'data-lineage-link href="https://discover.familytreedna.com/mtdna/H1a%2B152/classic"'
        in mt_html
    )

    multi_y = results.CommandResult(command="lineage y", status="ok")
    multi_y.set_details(
        {
            "tree_calls": [
                {
                    "id": "yfull",
                    "name": "YFull YTree",
                    "version": "14.06.0",
                    "haplogroup": "R-M269",
                    "haplogroup_marker": "M269;PF6517;etc.",
                    "qc_score": "0.99",
                },
                {
                    "id": "ftdna",
                    "name": "FamilyTreeDNA Y-DNA Haplotree",
                    "version": "2026-03-26",
                    "haplogroup": "R-U106",
                    "haplogroup_marker": "U106",
                    "qc_score": "0.98",
                },
            ]
        }
    )
    multi_y_html = result_card.render_card(multi_y)
    assert "Haplogroups by tree" in multi_y_html
    assert 'data-lineage-link href="https://www.yfull.com/tree/R-M269/"' in multi_y_html
    assert (
        'data-lineage-link href="https://discover.familytreedna.com/y-dna/U106/classic"'
        in multi_y_html
    )


def test_a_successful_retry_retires_the_failed_card(tmp_path):
    """PR #1143 review: after a failed attempt, the successful retry removed
    the failed manifest but left its "Failed" card."""
    output = tmp_path / "s.vcf.gz"

    def failing(args):
        results.current_result().expect_output(output)
        raise WGSExtractError("boom")

    def succeeding(args):
        results.current_result().expect_output(output)
        output.write_bytes(b"x")
        results.current_result().add_output(output, "snps")

    assert dispatch(failing, tmp_path, card=True) == 1
    assert (tmp_path / "s.vcf.failed.card.html").is_file()
    assert dispatch(succeeding, tmp_path, card=True) == 0
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["manifests", "s.vcf.card.html", "s.vcf.gz"]
    assert (tmp_path / "manifests" / "s.vcf.manifest.json").is_file()


def test_a_card_that_cannot_be_locked_keeps_the_manifest(tmp_path, monkeypatch):
    """PR #1143 review: a card lock that couldn't be taken ended the run
    without its manifest."""
    output = tmp_path / "s.txt"
    locks = tmp_path / "state" / "card-locks"
    locks.parent.mkdir(exist_ok=True)
    locks.write_text("not a folder", encoding="utf-8")  # so no lock can be taken
    monkeypatch.setattr(
        "wgsextract_cli.core.last_run.state_directory", lambda: tmp_path / "state"
    )

    def command(args):
        output.write_text("x", encoding="utf-8")
        results.current_result().add_output(output, "out")

    assert dispatch(command, tmp_path, card=True) == 0
    assert (tmp_path / "manifests" / "s.txt.manifest.json").is_file()
    assert not (tmp_path / "s.txt.card.html").exists()


def test_card_hides_paths_with_spaces(tmp_path):
    """PR #1143 review: the path pass stopped at spaces, leaving folders such
    as "Private Ward" in the card."""
    ward = tmp_path / "Clinical Study" / "Private Ward"
    ward.mkdir(parents=True)
    sample, tool = ward / "sample one.bam", ward / "bin" / "wgse bwa"
    sample.write_bytes(b"x")
    tool.parent.mkdir()
    tool.write_text("x", encoding="utf-8")
    output = tmp_path / "out.txt"

    def command(args):
        results.current_result().add_input(sample)
        output.write_text("x", encoding="utf-8")
        results.current_result().add_output(output, "out")
        results.human_output(f"Read {sample}; skipped {tool}.")

    assert dispatch(command, tmp_path, card=True) == 0
    html = (tmp_path / "out.txt.card.html").read_text(encoding="utf-8")
    assert "Read sample one.bam; skipped wgse bwa." in html
    assert "Private Ward" not in html and "Clinical Study" not in html


def test_internal_steps_write_no_cards_when_config_asks_for_them(tmp_path):
    """PR #1143 review: with result_card = true, analyze's internal steps
    still wrote cards of their own."""
    from wgsextract_cli.core import config

    own = tmp_path / "own.toml"
    own.write_text("result_card = true\n", encoding="utf-8")
    try:
        config.set_config_path(own)
        config.reload_settings()
        assert "--no-card" in config.config_args()
    finally:
        config.set_config_path(None)
        config.reload_settings()


@pytest.mark.parametrize(
    ("fasta_name", "build", "expected_badge"),
    [
        ("hs37d5.fa.gz", "hg19", "hs37d5 [1K37g]"),
        ("chm13v2.0_maskedY.fa.gz", "t2t", "T2Tv20 [T2T CHM13]"),
        ("chm13v2.0.fa.gz", "t2t", "T2Tv20u [T2T CHM13]"),
        ("hg01243_v3.fna.gz", None, "THG1243v3 [T2T PR1]"),
        ("hg002xy_v2.7.fasta.gz", None, "THGv27 [T2T HG002]"),
        ("custom.fa", "hg19", "GRCh37"),
        ("custom.fa", "hg38", "GRCh38"),
        ("custom.fa", "t2t", "T2T CHM13"),
    ],
)
def test_card_shows_model_tag_or_major_build_for_reference(
    tmp_path, fasta_name, build, expected_badge
):
    ref = tmp_path / fasta_name
    ref.write_text(">chr1\nA\n", encoding="utf-8")
    result = results.CommandResult("inspect")
    result.set_reference(ref, build)
    html = result_card.render_card(result)
    assert f"Reference</th><td>{fasta_name}" in html
    assert expected_badge in html
    assert f'{fasta_name} <span class="muted">hg19</span>' not in html
    assert f'{fasta_name} <span class="muted">t2t</span>' not in html


@pytest.mark.parametrize(
    "status,score,candidates",
    [
        ("called", 3, [{"haplogroup": "R1b1a1b", "derived_markers": ["M269"]}]),
        (
            "tie",
            0,
            [
                {"haplogroup": "R1b1a1b", "derived_markers": ["M269"]},
                {"haplogroup": "R1b1a1b1a1", "derived_markers": ["U106"]},
            ],
        ),
        ("no_positive_evidence", None, []),
    ],
)
def test_clade_finder_tree_card_shows_score_candidates_and_terminal_links(
    status, score, candidates
):
    result = results.CommandResult(command="lineage y", status="ok")
    result.set_details(
        {
            "algorithm": "clade-finder",
            "tree_calls": [
                {
                    "id": "yfull",
                    "name": "YFull YTree",
                    "status": status,
                    "haplogroup": candidates[0]["haplogroup"]
                    if status == "called"
                    else "NA",
                    "score": score,
                    "candidates": candidates,
                }
            ],
        }
    )
    html = result_card.render_card(result)
    assert "QC Score" not in html
    assert '<th class="num">Score</th>' in html
    assert f'<td class="num">{score if score is not None else "—"}</td>' in html
    for candidate in candidates:
        assert candidate["haplogroup"] in html
        assert f"https://www.yfull.com/tree/{candidate['haplogroup']}/" in html
    if not candidates:
        assert "data-lineage-link href=" not in html


def test_3157_published_manifest_survives_stale_card_directory(tmp_path):
    result = results.CommandResult(command="inspect", status="ok")
    output = tmp_path / "sample.txt"
    output.write_text("data")
    result.add_output(output, "report")
    manifest = results.manifest_path_for(output)
    old = result_card.reports_dir_for(tmp_path) / (
        manifest.name.removesuffix(results.MANIFEST_SUFFIX)
        + ".failed"
        + result_card.CARD_SUFFIX
    )
    old.mkdir(parents=True)
    assert result_card.publish(result, None) == manifest
    assert manifest.is_file()
    assert old.is_dir()
