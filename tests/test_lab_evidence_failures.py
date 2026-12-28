"""Install Lab must produce failing verdicts for incomplete evidence."""

import json

import pytest

from scripts.installlab import gui_oracle, lab, oracle


def test_3155_gui_result_requires_object(tmp_path):
    (tmp_path / "setup-result.json").write_text("[]")
    judge = object.__new__(gui_oracle.GuiOracle)
    judge.results = tmp_path
    with pytest.raises(ValueError, match="object"):
        judge.result_file("setup-result.json")


@pytest.mark.parametrize(
    "snapshot",
    [
        "",
        "\n",
        "error\tinventory walk failed\n",
        "error\tinventory scheduled tasks failed: Access denied\n",
    ],
)
def test_3155_control_rejects_incomplete_snapshots(tmp_path, snapshot):
    (tmp_path / "lab-run.json").write_text('{"product":"cli"}')
    for name in ("baseline", "after_uninstall"):
        (tmp_path / f"inventory-{name}.txt").write_text(snapshot)
    assert not lab.report_control(tmp_path, "linux")


@pytest.mark.parametrize("rows", ["1,0,0,0,0,5\n", "20,0\n"])
def test_3155_info_missing_or_malformed_chromosome(tmp_path, rows):
    judge = oracle.Oracle(tmp_path, "nonce", {})
    for folder, suffix in (("info", "bam"), ("info_cram", "cram")):
        path = judge.output(
            folder, "manifests", f"HG00096.hg19-mini.{suffix}.wgse_info.json"
        )
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"chrom_table_csv": rows}))
    with pytest.raises(ValueError, match="chromosome 20"):
        judge._info()


@pytest.mark.parametrize("option", ["update_from", "install_dir"])
def test_3155_windows_rejects_unimplemented_options(tmp_path, option, monkeypatch):
    monkeypatch.setattr(
        lab,
        "fetch_dataset",
        lambda cache: pytest.fail("attempted dataset fetch before option rejection"),
    )
    with pytest.raises(SystemExit, match="Windows"):
        lab.run_scenario(
            "windows", "install", "", tmp_path / "run", **{option: "unsupported"}
        )
    assert not (tmp_path / "run").exists()


def test_3155_dataset_rebuilds_truncated_cache(tmp_path, monkeypatch):
    import hashlib
    import tarfile
    import zipfile

    zipped = tmp_path / "wgsextract-benchmark-hg19-mini.zip"
    with zipfile.ZipFile(zipped, "w") as out:
        out.writestr("hg19-mini-hg00096/data", b"complete")
    monkeypatch.setattr(
        lab, "DATASET_SHA256", hashlib.sha256(zipped.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(lab.housekeeping, "mark_used", lambda key: None)
    (tmp_path / "dataset.tar.gz").write_bytes(b"truncated gzip")
    archive = lab.fetch_dataset(tmp_path)
    with tarfile.open(archive) as result:
        assert result.extractfile("hg19-mini-hg00096/data").read() == b"complete"


def test_3155_dataset_failure_does_not_publish_partial(tmp_path, monkeypatch):
    import hashlib
    import zipfile

    zipped = tmp_path / "wgsextract-benchmark-hg19-mini.zip"
    # The required directory is absent, so tar.add raises a real FileNotFoundError.
    with zipfile.ZipFile(zipped, "w") as out:
        out.writestr("wrong/data", b"complete")
    monkeypatch.setattr(
        lab, "DATASET_SHA256", hashlib.sha256(zipped.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(lab.housekeeping, "mark_used", lambda key: None)
    with pytest.raises(FileNotFoundError):
        lab.fetch_dataset(tmp_path)
    assert not (tmp_path / "dataset.tar.gz").exists()


@pytest.fixture
def failed_guest(tmp_path, monkeypatch):
    import subprocess
    import sys
    from contextlib import nullcontext

    class Machine:
        serve_host = guest_host = "127.0.0.1"
        results_in_guest = guest_scripts_in_guest = "/lab"

        def __init__(self, *args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def exec(self, env, command):
            return subprocess.run(
                [sys.executable, str(tmp_path / "missing-scenario.py")],
                capture_output=True,
            ).returncode

    serve = tmp_path / "serve"
    serve.mkdir()
    for name in ("dataset.tar.gz", "wgsextract-cli.tar.gz"):
        (serve / name).write_bytes(b"fixture")
    monkeypatch.setitem(lab.MACHINES, "linux", Machine)
    monkeypatch.setattr(lab, "fetch_dataset", lambda cache: serve / "dataset.tar.gz")
    monkeypatch.setattr(
        lab, "build_artifacts", lambda *args: {"serve": serve, "guest": tmp_path}
    )
    monkeypatch.setattr(lab, "stage_cli_release", lambda *args, **kwargs: None)
    monkeypatch.setattr(lab, "http_server", lambda *args: nullcontext(12345))
    monkeypatch.setattr(lab, "dataset_dir", lambda: tmp_path)
    return tmp_path


def test_3155_scenario_execution_failure_propagates(failed_guest):
    with pytest.raises(SystemExit, match="scenario.*failed"):
        lab.run_scenario("linux", "install", "", failed_guest / "run")


@pytest.mark.parametrize("no_judge", [False, True])
def test_3155_failed_guest_still_gets_verdict_unless_no_judge(failed_guest, no_judge):
    args = lab.argparse.Namespace(
        target="linux",
        mode="install",
        sabotage=None,
        out=failed_guest / "run",
        gui_repo=None,
        gui_installer=None,
        test_sign=False,
        install_dir=None,
        update_from=None,
        no_apt_cache=True,
        no_judge=no_judge,
    )
    with pytest.raises(SystemExit) as exc:
        lab.cmd_run(args)
    verdict = failed_guest / "run/results/verdict.json"
    if no_judge:
        assert exc.value.code != 0
        assert not verdict.exists()
    else:
        assert verdict.exists()
        assert exc.value.code == 1
        assert not json.loads(verdict.read_text())["passed"]


def test_3155_selftest_judges_each_failed_guest(failed_guest, monkeypatch, capsys):
    monkeypatch.setattr(lab.housekeeping, "LAB", failed_guest)
    monkeypatch.setattr(
        lab, "SABOTAGES", {"first": ["step.install"], "second": ["step.install"]}
    )
    with pytest.raises(SystemExit) as exc:
        lab.cmd_selftest(lab.argparse.Namespace(target="linux", no_apt_cache=True))
    verdicts = list((failed_guest / "runs").glob("*/results/verdict.json"))
    assert len(verdicts) == 2
    assert exc.value.code == 1
    assert "SELFTEST:" in capsys.readouterr().out
