import json
import sys
import time
from pathlib import Path

import pytest

from scripts.benchmark_microarray_parallel import export_hashes, main, measure


@pytest.fixture(autouse=True)
def _fast_wait4_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use a short wait4 polling interval so short-lived test commands do not
    sit idle for 100 ms after exiting."""
    real_sleep = time.sleep
    monkeypatch.setattr(
        time,
        "sleep",
        lambda seconds: real_sleep(min(seconds, 0.005)),
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux wait4 resource accounting")
def test_cpu_accounting_includes_reaped_descendants(tmp_path: Path) -> None:
    child = (
        "import time; end=time.process_time()+0.3\nwhile time.process_time()<end: pass"
    )
    command = [
        sys.executable,
        "-c",
        f"import subprocess,sys; subprocess.run([sys.executable,'-c',{child!r}],check=True)",
    ]
    result = measure(command, tmp_path / "measurement")
    assert result["cpu_seconds"] >= 0.25
    assert result["wall_seconds"] >= 0.25
    assert result["peak_process_rss_bytes"] > 0
    assert result["sampled_peak_tree_rss_bytes"] > 0


def test_export_comparison_ignores_variable_intermediates(tmp_path: Path) -> None:
    (tmp_path / "kit_CombinedKit.txt").write_text(
        "stable\n", encoding="utf-8", newline="\n"
    )
    (tmp_path / "kit.vcf.gz").write_bytes(b"variable headers")
    (tmp_path / "stderr.log").write_text("timing\n", encoding="utf-8", newline="\n")
    hashes = export_hashes(tmp_path)
    assert set(hashes) == {"kit_CombinedKit.txt"}
    (tmp_path / "kit_CombinedKit.txt").write_text(
        "changed\n", encoding="utf-8", newline="\n"
    )
    assert export_hashes(tmp_path) != hashes


def test_zipped_vendor_exports_compare_by_content_not_archive_time(
    tmp_path: Path,
) -> None:
    import zipfile

    def kit(folder: Path, when: tuple[int, ...], text: str) -> Path:
        folder.mkdir()
        member = zipfile.ZipInfo("kit_23andMe_V5.txt", date_time=when)
        with zipfile.ZipFile(folder / "kit_23andMe_V5.zip", "w") as archive:
            archive.writestr(member, text)
        return folder

    serial = export_hashes(kit(tmp_path / "a", (2026, 1, 1, 0, 0, 0), "rs1\tAA\n"))
    parallel = export_hashes(kit(tmp_path / "b", (2026, 6, 1, 9, 30, 0), "rs1\tAA\n"))
    changed = export_hashes(kit(tmp_path / "c", (2026, 1, 1, 0, 0, 0), "rs1\tAG\n"))
    assert set(serial) == {"kit_23andMe_V5.zip"}
    assert serial == parallel
    assert changed != serial


@pytest.mark.skipif(sys.platform != "linux", reason="Linux wait4 resource accounting")
def test_failed_measurement_does_not_report_success(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="failed"):
        measure([sys.executable, "-c", "raise SystemExit(7)"], tmp_path / "failed")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux benchmark harness")
@pytest.mark.parametrize("existing_directory", [False, True])
def test_reference_symlink_keeps_its_library_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_directory: bool
) -> None:
    if existing_directory:
        (tmp_path / "output").mkdir()
    actual = tmp_path / "elsewhere" / "genome.fa"
    actual.parent.mkdir()
    actual.write_text(">chr20\nA\n", encoding="utf-8", newline="\n")
    alias = tmp_path / "library" / "genomes" / "genome.fa"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(actual)
    bam, config, targets = (
        tmp_path / "sample.bam",
        tmp_path / "config.toml",
        tmp_path / "targets.tab",
    )
    for path in (bam, config, targets):
        path.write_bytes(b"fixture")

    # The benchmarked interpreter: it records the command line it was given.
    python = tmp_path / "python"
    python.write_text(
        f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(python))
    monkeypatch.setattr(
        "sys.argv",
        [
            "benchmark_microarray_parallel.py",
            "--input",
            str(bam),
            "--ref",
            str(alias),
            "--config",
            str(config),
            "--ref-vcf-tab",
            str(targets),
            "--outdir",
            str(tmp_path / "output"),
        ],
    )
    with pytest.raises(RuntimeError, match="failed"):
        main()
    argv = json.loads(
        (tmp_path / "output" / "1-serial" / "stdout.log").read_text(encoding="utf-8")
    )
    assert Path(argv[argv.index("--ref") + 1]) == alias


@pytest.mark.skipif(sys.platform != "linux", reason="Linux benchmark harness")
def test_partial_comparison_requires_a_fresh_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "scripts.benchmark_microarray_parallel.measure",
        lambda *_: pytest.fail("benchmark started with stale outputs"),
    )
    out = tmp_path / "out"
    (out / "1-serial").mkdir(parents=True)
    (out / "1-serial" / "old_CombinedKit.txt").write_text("old")
    argv = ["benchmark_microarray_parallel.py", "--outdir", str(out)]
    for flag, name in [
        ("--input", "sample.bam"),
        ("--ref", "ref.fa"),
        ("--config", "config.toml"),
        ("--ref-vcf-tab", "ref.tab"),
    ]:
        path = tmp_path / name
        path.write_text("input")
        argv.extend([flag, str(path)])
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit):
        main()
    assert "fresh output directory" in capsys.readouterr().err
