"""report-issue: redacted, pre-filled GitHub bug reports (CLI and API)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path
from uuid import uuid4

import pytest

from tests.fakes.pixi import FakePixi
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.session_probe_cache import install_session_probe_cache
from tests.vcf_pipeline_helpers import install_cached_build_parser
from wgsextract_cli import api
from wgsextract_cli.core import issue_report
from wgsextract_cli.core.issue_report.redaction import Redactor
from wgsextract_cli.core.last_run import last_run_path, state_directory
from wgsextract_cli.main import main

USER = "jdoe42"
HOST = "jdoes-macbook.local"
SAMPLE = "Jane_Q_Public"
# A fake token in the shape the redactor must catch.
FAKE_TOKEN = "ghp_0123456789abcdefghijABCDEFGHIJ"  # gitleaks:allow


@pytest.fixture(autouse=True)
def _this_computer(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> list[str]:
    """A recognisable user and computer name, steady environment lines, no
    tool probing and a browser that records instead of opening."""
    monkeypatch.setattr("getpass.getuser", lambda: USER)
    monkeypatch.setattr("platform.node", lambda: HOST)
    monkeypatch.setattr(
        issue_report, "environment_lines", lambda **kwargs: ["- OS: TestOS 1.0, x86_64"]
    )
    monkeypatch.setattr(
        issue_report, "tool_versions", lambda extra=(): {"samtools": "1.24"}
    )
    opened: list[str] = []
    monkeypatch.setattr(
        "webbrowser.open", lambda url, new=0: opened.append(url) or True
    )
    install_cached_build_parser(monkeypatch)
    install_session_probe_cache(monkeypatch, tmp_path_factory)
    return opened


def _cli(capfd: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    try:
        main(list(argv))
        code = 0
    except SystemExit as e:
        code = int(e.code or 0)
    out, err = capfd.readouterr()
    return code, out, err


def _issue_fields(url: str) -> dict[str, str]:
    query = urllib.parse.urlsplit(url).query
    return {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}


def _fail_info(capfd: pytest.CaptureFixture[str], tmp_path: Path) -> Path:
    """Run 'info' on a corrupt BAM in the user's home, named after the sample."""
    folder = Path.home() / "genomes" / SAMPLE
    folder.mkdir(parents=True)
    bam = folder / f"{SAMPLE}.hg38.bam"
    bam.write_bytes(b"not a BAM")
    code, _, err = _cli(
        capfd, "inspect", "--input", str(bam), "--outdir", str(tmp_path)
    )
    assert code == 1 and "Invalid alignment input" in err
    return bam


def test_failed_run_report_names_the_failure_but_nothing_personal(
    capfd: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _fail_info(capfd, tmp_path)

    code, out, _ = _cli(capfd, "report-issue", "--json", "--print")

    assert code == 0
    details = json.loads(out)["details"]
    fields = _issue_fields(details["url"])
    assert details["source"] == "last run"
    assert fields["title"] == "inspect failed (exit code 1)"
    assert "Invalid alignment input <path>/<file>.bam" in fields["diagnostics"]
    assert "exit code 1" in fields["diagnostics"]
    assert "--input <path>/<file>.bam" in fields["diagnostics"]
    saved = Path(details["file"]).read_text(encoding="utf-8")
    for leak in (str(Path.home()), USER, HOST, "jdoes-macbook", SAMPLE, "genomes"):
        for text in (details["url"], fields["title"], fields["diagnostics"], saved):
            assert leak.lower() not in text.lower(), (leak, text)


def test_2009_report_redacts_the_last_failed_scheduled_job(
    capfd: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _fail_info(capfd, tmp_path)
    jobs = state_directory() / "server" / "jobs"
    jobs.mkdir(parents=True)
    job = str(uuid4())
    receipt = {
        "id": job,
        "schema": "wgsextract.job/1",
        "kind": "job",
        "op": "sort",
        "status": "failed",
        "error": {"kind": "tool", "message": f"Could not read {SAMPLE}.bam"},
        "exit_code": 2,
    }
    (jobs / f"{job}.json").write_text(json.dumps(receipt), encoding="utf-8")
    (jobs / f"{job}.log").write_text(
        f"sort: invalid header\nsort: authorization={FAKE_TOKEN}\n", encoding="utf-8"
    )
    query = str(uuid4())
    (jobs / f"{query}.json").write_text(
        json.dumps({**receipt, "id": query, "kind": "query", "op": "tools/list"}),
        encoding="utf-8",
    )
    last_run_path(failed=True).write_text(
        json.dumps({"schema": "wgsextract.last-run/1", "result": {"command": "serve"}}),
        encoding="utf-8",
    )

    code, out, _ = _cli(capfd, "report-issue", "--last-failed", "--json", "--print")

    assert code == 0
    draft = _issue_fields(json.loads(out)["details"]["url"])
    assert draft["title"].startswith("sort failed (exit code 2")
    assert "sort: invalid header" in draft["diagnostics"]
    assert SAMPLE not in draft["diagnostics"]
    assert FAKE_TOKEN not in draft["diagnostics"]


def test_a_result_file_does_not_garble_the_report(
    capfd: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # Issue #554: the app passes --result-file .../result.json to every run, and
    # its stem was redacted as a sample name everywhere: "--<sample>-file".
    folder = Path.home() / "genomes" / SAMPLE
    folder.mkdir(parents=True)
    bam = folder / f"{SAMPLE}.hg38.bam"
    bam.write_bytes(b"not a BAM")
    result = tmp_path / "gui-result" / "result.json"
    result.parent.mkdir()
    code, _, _ = _cli(
        capfd, "inspect", "--input", str(bam), "--outdir", str(tmp_path),
        "--result-file", str(result),
    )  # fmt: skip
    assert code == 1

    code, out, _ = _cli(capfd, "report-issue", "--json", "--print")

    diagnostics = _issue_fields(json.loads(out)["details"]["url"])["diagnostics"]
    assert "--result-file <path>/" in diagnostics
    assert "--<sample>-file" not in diagnostics
    assert SAMPLE.lower() not in diagnostics.lower()


def test_last_failed_reports_the_failure_after_a_later_success(
    capfd: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _fail_info(capfd, tmp_path)
    assert _cli(capfd, "tools", "check", "--tool", "tar")[0] == 0

    report = api.support.build_issue_report(api.ReportIssueParams())
    failed = api.support.build_issue_report(api.ReportIssueParams(last_failed=True))

    assert report.title == "Problem with 'tools check'"
    assert any("--last-failed" in note for note in report.notes)
    assert failed.source == "last failed run"
    assert "Invalid alignment input" in failed.diagnostics


@pytest.mark.parametrize(
    ("text", "secret", "placeholder"),
    [
        ("Cannot open /home/jdoe42/data/x.cram", "/home/jdoe42", "<path>/<file>.cram"),
        (
            'Reading "/data/wgsextract_cli/PrivateProject/output.log"',
            "PrivateProject",
            "<path>/<file>.log",
        ),
        (
            'File "/data/notwgsextract_cli/PrivateProject/module.py"',
            "PrivateProject",
            "<path>/module.py",
        ),
        (
            'File "/data/site-packages/wgsextract_cli/PrivateProject/module.py"',
            "PrivateProject",
            "<path>/module.py",
        ),
        (r"Missing C:\Users\jdoe42\JaneQ.vcf.gz", "JaneQ", "<path>/<file>.vcf.gz"),
        (
            "'/Volumes/Jane Q Public/J Q.bam' bad",
            "Jane Q Public",
            "'<path>/<file>.bam'",
        ),
        ("from Jane_Q_Public.bam ok", SAMPLE, "<file>.bam"),
        ("reading out/x/Jane_Q_Public.bam", SAMPLE, "reading <path>/<file>.bam"),
        ("--outdir out/jane/results/x", "jane", "<path>/<name>"),
        ("logged in as jdoe42 on jdoes-macbook", USER, "<user> on <host>"),
        ("mail jane@example.org", "jane@", "<email>"),
        (f"token={FAKE_TOKEN}", "ghp_", "token=<secret>"),
        ("--api-key s3cr3t-value done", "s3cr3t", "--api-key <redacted>"),
        ('password="correct horse battery" next', "horse", 'password="<redacted>"'),
        ('{"api_key": "s3cr3t-value"}', "s3cr3t", '"api_key": "<redacted>"'),
        (
            r"Cannot open C:\Data\Jane Q Public WGS.bam",
            "Public",
            "open <path>/<file>.bam",
        ),
        (
            "Cannot open /data/Jane Q Public.cram now",
            "Public",
            "<path>/<file>.cram now",
        ),
        (
            "get https://data.example.org/Jane%20Q/Jane%20Q_ref.fa failed",
            "Jane",
            "https://<server>/<path>/<file>.fa failed",
        ),
        (
            "get https://ftp.ebi.ac.uk/pub/Jane%5FQ%5FPublic.bam",
            "Jane",
            "https://ftp.ebi.ac.uk/<path>/<file>.bam",
        ),
        ("several samples (Ann_Lee, Bo_Kim); split", "Ann_Lee", "samples (<sample>)"),
        ("@RG ID:1 SM:Ann_Lee", "Ann_Lee", "SM:<sample>"),
        (
            "  HTT (Huntington disease, AD): CAG 17/45 [CI 16-18/44-46] pathogenic",
            "17/45",
            "genetic result removed",
        ),
        ("Sample sex: female (from chrX/chrY coverage)", "female", "genetic result"),
        ("Mitochondrial haplogroup: H16a1", "H16a1", "genetic result removed"),
        ("Authorization: Bearer abc.def.ghi1234", "abc.def", "<secret>"),
        (
            "https://u:pw@host.org/f.vcf?sig=xyz ok",
            "sig=xyz",
            "https://<server>/<path>/<file>.vcf",
        ),
        ("read A00123:8:H7KJ2DSXY:1:1101:1000:2000 bad", "H7KJ2DSXY", "<read>"),
        ("chr1\t10177\trs367896724\tA\tAC\t100\tPASS\t.", "rs367896724", "<data line"),
        ("rs4477212\t1\t82154\tAA", "rs4477212", "<data line"),
        ("chr7 117559590 rs113993960 ATCT A", "rs113993960", "<data line"),
        ("ACGT" * 10, "ACGTACGT", "<data line"),
    ],
)
def test_redactor_removes_identifying_text(
    text: str, secret: str, placeholder: str
) -> None:
    redactor = Redactor(
        home="/home/jdoe42",
        users=[USER],
        hosts=[HOST, "jdoes-macbook"],
        sensitive=[SAMPLE],
    )
    cleaned = redactor.text(text)
    assert secret.lower() not in cleaned.lower()
    assert placeholder in cleaned


@pytest.mark.parametrize("extension", ["parquet", "sqlite"])
@pytest.mark.parametrize("name", ["Jane_Doe", "Jane Doe"])
def test_1215_redacts_bare_variant_table_names(extension: str, name: str) -> None:
    filename = f"{name}_variants.{extension}"
    cleaned = Redactor().text(f"Failed to write {filename}.")
    assert "Jane" not in cleaned and "Doe" not in cleaned
    assert f"<file>.{extension}." in cleaned


def test_redactor_keeps_what_diagnoses_a_problem() -> None:
    redactor = Redactor.for_this_computer(safe_names=["hs38DH"])
    text = (
        'File "/opt/env/lib/python3.12/site-packages/wgsextract_cli/core/x.py", '
        "line 3\nRunning: /usr/bin/samtools view -T /refs/hs38DH.fa.gz in.bam "
        "chrM:1-16569, 8 threads"
    )
    cleaned = redactor.text(text)
    assert "<site-packages>/wgsextract_cli/core/x.py" in cleaned
    assert "<path>/samtools view -T <path>/hs38DH.fa.gz <file>.bam" in cleaned
    assert "chrM:1-16569, 8 threads" in cleaned


def test_command_line_paths_with_spaces_are_reduced_whole() -> None:
    redactor = Redactor(sensitive=["Jane Q Public"])
    argv = ["inspect", "--input", r"C:\Data\Jane Q Public.bam", "--ref=/r/my ref.fa"]
    assert redactor.argv(argv) == [
        "inspect",
        "--input",
        "<path>/<file>.bam",
        "--ref=<path>/<file>.fa",
    ]


def test_public_download_urls_keep_their_path() -> None:
    url = "https://ftp.ebi.ac.uk/pub/databases/x/GRCh38_full.fa.gz"
    assert Redactor().text(f"Downloading {url}.") == f"Downloading {url}."


def test_1709_encoded_sample_path_is_private_even_on_a_public_host() -> None:
    redactor = Redactor(sensitive=["Example Person"])
    url = "https://ftp.ebi.ac.uk/uploads/Example%20Person.vcf.gz?signature=example"

    cleaned = redactor.text(f"Could not download {url}.")

    assert "https://ftp.ebi.ac.uk/<path>/<file>.vcf.gz." in cleaned
    assert all(
        part not in cleaned for part in ("Example%20Person", "uploads", "signature")
    )
    assert (
        redactor.counts["URL path"] == redactor.counts["URL credentials or query"] == 1
    )


def test_settings_lists_are_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    from wgsextract_cli.core.config import settings

    private = str(Path.home() / "PrivateOwner" / f"{SAMPLE}.vcf.gz")
    monkeypatch.setitem(settings, "vcf_input_paths", [private])
    lines = "\n".join(issue_report.settings_lines(Redactor.for_this_computer()))
    assert 'vcf_input_paths = ["<path>/<file>.vcf.gz"]' in lines
    assert "PrivateOwner" not in lines and SAMPLE not in lines


def test_sample_names_from_the_input_header_are_redacted(tmp_path: Path) -> None:
    from wgsextract_cli.core.dependencies import get_tool_path

    if get_tool_path("samtools") is None:
        pytest.skip("samtools not installed")
    sam = tmp_path / "cohort.sam"
    sam.write_text("@HD\tVN:1.6\n@RG\tID:1\tSM:Ann_Lee\n", encoding="utf-8")
    run = issue_report.RunRecord(
        "last run",
        {
            "command": "call small",
            "exit_code": 1,
            "status": "failed",
            "error": {"message": "Unexpected read group for Ann_Lee"},
            "provenance": {"params": {"input": str(sam)}},
        },
    )
    report = issue_report.build_report(run=run, probe_tools=lambda used: {})
    assert "Ann_Lee" not in report.url and "Ann_Lee" not in report.diagnostics
    assert "Unexpected read group for <sample>" in report.diagnostics


@pytest.fixture
def pixi_only_tools(request: pytest.FixtureRequest) -> None:
    """samtools and bcftools only in the CLI's Pixi environment, not on PATH."""
    if sys.platform == "win32":
        pytest.skip("a batch file (the fake pixi) can't take a multi-line argument")
    real = {tool: shutil.which(tool) for tool in ("samtools", "bcftools")}
    if not all(real.values()):
        pytest.skip("needs real samtools and bcftools")
    pixi: FakePixi = request.getfixturevalue("fake_pixi")
    prefix = pixi.env("default", locked=tuple(real))
    for tool, path in real.items():
        assert path
        (prefix / "bin" / tool).symlink_to(path)


@pytest.mark.usefixtures("pixi_only_tools")
@pytest.mark.parametrize(
    ("name", "header"),
    [
        ("cohort.sam", "@HD\tVN:1.6\n@RG\tID:1\tSM:Ann_Lee\n"),
        (
            "cohort.vcf",
            "##fileformat=VCFv4.2\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tAnn_Lee\n",
        ),
    ],
    ids=["samtools", "bcftools"],
)
def test_1314_header_samples_are_redacted_with_pixi_only_tools(
    tmp_path: Path, name: str, header: str
) -> None:
    """Issue #1314: with the tools reachable only through Pixi, the header
    probe could not start them and the sample name reached the report."""
    data = tmp_path / name
    data.write_text(header, encoding="utf-8")
    run = issue_report.RunRecord(
        "last run",
        {
            "command": "call small",
            "exit_code": 1,
            "status": "failed",
            "error": {"message": "No reads or calls for Ann_Lee"},
            "provenance": {"params": {"input": str(data)}},
        },
    )
    report = issue_report.build_report(run=run, probe_tools=lambda used: {})
    assert "Ann_Lee" not in _report_text(report)
    assert "No reads or calls for <sample>" in report.diagnostics


def test_1314_interrupt_does_not_leave_header_probe_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import utils
    from wgsextract_cli.core.dependencies import get_tool_path
    from wgsextract_cli.core.results import CommandResult

    if get_tool_path("samtools") is None:
        pytest.skip("samtools not installed")
    sam = tmp_path / "cohort.sam"
    sam.write_text("@HD\tVN:1.6\n", encoding="utf-8")
    result = CommandResult(command="info")
    result.provenance.params = {"input": str(sam)}

    def interrupt(**_kwargs: object) -> None:
        raise KeyboardInterrupt

    # Stand in for a slow external tool and Ctrl-C during its OS pipe wait.
    with utils.popen(
        [Path(sys.executable), "-c", "import time; time.sleep(60)"],
        stdout=subprocess.PIPE,
        text=True,
    ) as probe:
        monkeypatch.setattr(utils, "popen", lambda *args, **kwargs: probe)
        monkeypatch.setattr(probe, "communicate", interrupt)
        try:
            with pytest.raises(KeyboardInterrupt):
                api.support.build_issue_report(api.ReportIssueParams(), result=result)
            assert probe.poll() is not None
        finally:
            if probe.poll() is None:
                probe.kill()


def _report_text(report: issue_report.IssueReport) -> str:
    return "\n".join((report.url, report.title, report.diagnostics))


def test_batch_sample_names_stay_out_of_the_report(
    capfd: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    batch = tmp_path / "people.csv"
    batch.write_text(
        "name,input\nRobin_Roe,/data/missing/a.bam\nKim Lee,/data/missing/b.bam\n",
        encoding="utf-8",
    )
    code, _, err = _cli(
        capfd,
        "workflow",
        "run",
        "--batch",
        str(batch),
        "--outdir",
        str(tmp_path / "out"),
    )
    assert code != 0 and "Robin_Roe" in err  # the run itself names them

    report = api.support.build_issue_report(api.ReportIssueParams())

    assert report.title.startswith("workflow run failed (exit code")
    assert "Batch analysis failed for sample(s): <sample>" in report.diagnostics
    for leak in ("Robin_Roe", "Robin", "Kim Lee"):
        assert leak not in _report_text(report), leak


@pytest.mark.parametrize(
    "fmt",
    [
        "%(levelname)s %(message)s",  # LogTail
        "%(asctime)s %(levelname)s %(message)s",  # the run log
        "[%(asctime)s] %(levelname)s: %(message)s",  # the console, with symbols
    ],
)
def test_data_lines_are_removed_behind_a_log_prefix(
    fmt: str, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from wgsextract_cli.cli.bootstrap import EmojiFormatter
    from wgsextract_cli.core.last_run import LogTail

    tail = LogTail()
    tail.setFormatter(
        EmojiFormatter(fmt, datefmt="%H:%M:%S")
        if fmt.startswith("[")
        else logging.Formatter(fmt)
    )
    logger = logging.getLogger("test-report-data-lines")
    caplog.set_level(logging.INFO, logger=logger.name)
    logger.addHandler(tail)
    try:
        logger.warning("rs4680\t22\t19951271\tAG")
        logger.warning("rs4680 22 19951271 AG")
        logger.info("ACGT" * 9)
        logger.warning("Haplogroup: H16a1")
        logger.warning("Kept: 3 markers")
    finally:
        logger.removeHandler(tail)
    run = issue_report.RunRecord(
        "last run", {"command": "microarray"}, list(tail.lines)
    )

    report = issue_report.build_report(run=run, probe_tools=lambda used: {})

    for leak in ("rs4680", "19951271", "ACGTACGT", "H16a1"):
        assert leak not in _report_text(report), leak
    assert report.diagnostics.count("<data line removed>") == 3
    assert "Kept: 3 markers" in report.diagnostics


def test_working_copy_folder_name_is_redacted_from_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wgsextract_cli.core.config import settings

    private = "FamilyGenomesCache"
    monkeypatch.setitem(
        settings, "storage", {"working_copy_dir": str(Path.home() / private)}
    )
    run = issue_report.RunRecord("last run", {}, [f"Cache miss in {private}"])
    report = issue_report.build_report(run=run, probe_tools=lambda used: {})
    assert "Cache miss" in report.diagnostics
    assert private not in _report_text(report)


def test_folder_names_with_spaces_are_replaced_whole() -> None:
    import logging

    from wgsextract_cli.core.last_run import LogTail

    outdir = "/mnt/Genomes/Doe Family/results 2024"
    tail = LogTail()
    logger = logging.getLogger("test-report-folders")
    logger.addHandler(tail)
    try:
        logger.warning(r"Using D:\Genomes\Robert Doe\out")
        logger.warning(f"Writing to {outdir} now")
        logger.warning("Saved results 2024 for Doe Family")
    finally:
        logger.removeHandler(tail)
    manifest = {
        "command": "info",
        "outputs": [{"path": outdir, "kind": "directory"}],
        "provenance": {"params": {"outdir": outdir}},
    }
    run = issue_report.RunRecord("last run", manifest, list(tail.lines))

    report = issue_report.build_report(run=run, probe_tools=lambda used: {})

    for leak in ("Robert", "Doe", "2024"):
        assert leak not in _report_text(report), leak
    assert r"WARNING Using <path>/<name>" in report.diagnostics


def test_tool_versions_prefer_what_the_run_used() -> None:
    run = issue_report.RunRecord(
        "last run",
        {"command": "info", "provenance": {"tools": {"samtools": "1.20", "x": None}}},
    )
    report = issue_report.build_report(
        run=run, probe_tools=lambda used: {"samtools": "1.24", "x": "2.0"}
    )
    assert "- samtools: 1.20 (used by the run; installed now: 1.24)" in (
        report.diagnostics
    )
    assert "- x: 2.0" in report.diagnostics


def test_link_limit_is_a_bound_or_an_error() -> None:
    with pytest.raises(api.UsageError, match="at least 1000"):
        api.support.build_issue_report(api.ReportIssueParams(max_url_length=500))
    report = api.support.build_issue_report(api.ReportIssueParams())
    url = api.support.issue_url(report, max_length=1000)
    assert len(url) <= 1000
    with pytest.raises(api.UsageError, match="max-url-length"):
        api.support.issue_url(report, max_length=150)


def test_long_report_is_shortened_to_fit_the_link_and_says_so(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core.last_run import record_last_run
    from wgsextract_cli.core.results import CommandResult

    result = CommandResult(command="call small")
    result.exit_code, result.status = 1, "failed"
    log = [f"INFO step {i}: " + "x" * 150 for i in range(200)]
    record_last_run(result, log_tail=log, log_file=None)

    report = api.support.build_issue_report(
        api.ReportIssueParams(log_lines=100, max_url_length=3000)
    )
    path = api.support.save_issue_report(report, tmp_path)

    assert len(report.url) <= 3000
    assert report.truncated and "log tail cut from 100" in report.truncated[0]
    shown = _issue_fields(report.url)["diagnostics"]
    assert "Shortened to fit in a GitHub link" in shown
    assert report.file_name in shown and path.name == report.file_name
    saved = path.read_text(encoding="utf-8")
    assert "step 199" in saved and "step 100:" in saved and "step 99:" not in saved


def test_edited_report_gets_a_new_link_that_still_fits() -> None:
    import dataclasses

    report = api.support.build_issue_report(api.ReportIssueParams())
    edited = dataclasses.replace(
        report, title="New title", description="I ran it. " * 2000
    )
    url = api.support.issue_url(edited, max_length=4000)
    fields = _issue_fields(url)
    assert fields["title"] == "New title" and len(url) <= 4000


def test_api_and_cli_build_the_same_report(
    capfd: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _fail_info(capfd, tmp_path)
    args = ("--title", "It broke", "--description", "Ran info.", "--log-lines", "5")

    code, out, _ = _cli(capfd, "report-issue", *args, "--json", "--print")
    report = api.support.build_issue_report(
        api.ReportIssueParams(title="It broke", description="Ran info.", log_lines=5)
    )

    cli = json.loads(out)["details"]
    assert code == 0
    assert cli["url"] == report.url
    assert cli["diagnostics"] == report.diagnostics


def test_print_never_opens_the_browser_and_open_does(
    capfd: pytest.CaptureFixture[str], _this_computer: list[str]
) -> None:
    code, out, _ = _cli(capfd, "report-issue", "--print")
    assert code == 0 and _this_computer == []
    assert "https://github.com/WGSExtract/wgsextract-cli/issues/new?" in out

    code, out, _ = _cli(capfd, "report-issue", "--open", "--json")
    assert code == 0
    assert _this_computer == [json.loads(out)["details"]["url"]]
    assert json.loads(out)["details"]["opened"] is True


@pytest.mark.parametrize(("answer", "opens"), [("y", True), ("", False)])
def test_interactive_run_asks_before_opening(
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _this_computer: list[str],
    answer: str,
    opens: bool,
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: answer)

    assert _cli(capfd, "report-issue")[0] == 0
    assert bool(_this_computer) is opens


def test_default_issue_title_redacts_the_command_before_shortening(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "result.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "wgsextract.result/1",
                "command": f"inspect /data/{SAMPLE}/{'a' * 100}.bam",
                "exit_code": 1,
            }
        ),
        encoding="utf-8",
    )
    report = api.support.build_issue_report(api.ReportIssueParams(run=manifest))
    assert report.title == "inspect <path>/<file>.bam failed (exit code 1)"
    assert _issue_fields(report.url)["title"] == report.title


def test_report_on_a_manifest_or_run_log_and_reject_other_files(
    capfd: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    log = tmp_path / f"{SAMPLE}.log"
    log.write_text(
        f"INFO Reading {SAMPLE}.bam\nERROR boom in {Path.home()}/x\n", encoding="utf-8"
    )
    log.with_name(log.name + ".provenance.json").write_text(
        json.dumps(
            {
                "argv": ["--log-file", str(log), "call", "small", "-i", "S.bam"],
                "status": "failed",
            }
        ),
        encoding="utf-8",
    )
    report = api.support.build_issue_report(api.ReportIssueParams(run=log))
    assert report.title == "call small failed (exit code 1)"
    assert "ERROR boom in <path>/<name>" in report.diagnostics
    assert SAMPLE not in report.url and SAMPLE not in report.diagnostics

    other = tmp_path / "notes.json"
    other.write_text("{}", encoding="utf-8")
    code, _, err = _cli(capfd, "report-issue", "--run", str(other), "--print")
    assert code == 2 and "not a result manifest" in err


def test_environment_lines_includes_git_sha_and_git_file_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    from wgsextract_cli.core import runtime
    from wgsextract_cli.core.issue_report import environment as env_mod

    # 1. Source checkout using git rev-parse.
    monkeypatch.setattr(runtime, "source_checkout_root", lambda: tmp_path)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 0, stdout="deadbeef1\n", stderr=""
        ),
    )
    assert env_mod._install_type() == "source checkout, git deadbeef1"

    # 2. Pure-Python .git fallback when git executable is unavailable (worktree .git file + commondir).
    main_git = tmp_path / "main-git"
    wt_git = main_git / "worktrees" / "wt1"
    (main_git / "refs" / "heads").mkdir(parents=True)
    wt_git.mkdir(parents=True)
    (main_git / "refs" / "heads" / "feature").write_text(
        "0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8"
    )
    (wt_git / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
    (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")

    def _no_git(*_a: object, **_kw: object) -> object:
        raise FileNotFoundError("git")

    monkeypatch.setattr(runtime, "source_checkout_root", lambda: checkout)
    monkeypatch.setattr(subprocess, "run", _no_git)
    assert env_mod._install_type() == "source checkout, git 012345678"


def test_environment_lines_lists_numbered_redacted_folders_with_distinct_free_space(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import shutil
    from collections import namedtuple

    from wgsextract_cli.core import config
    from wgsextract_cli.core.issue_report import environment as env_mod

    Usage = namedtuple("Usage", ["total", "used", "free"])

    cwd_dir = tmp_path / "secret_user_cwd"
    ssd_out = tmp_path / "ssd_drive" / "private_output"
    ssd_tmp = tmp_path / "ssd_drive" / "private_tmp"
    nas_genomes = tmp_path / "nas_mount" / "family_genomes"
    nas_refs = tmp_path / "nas_mount" / "refs_folder"
    nas_extra = tmp_path / "nas_mount" / "extra_allowed"
    for d in (cwd_dir, ssd_out, ssd_tmp, nas_genomes, nas_refs, nas_extra):
        d.mkdir(parents=True)

    monkeypatch.chdir(cwd_dir)
    fake_settings = {
        "output_directory": str(ssd_out),
        "temp_directory": str(ssd_tmp),
        "mygenomes_library": str(nas_genomes),
        "reference_genome_library": str(nas_refs),
        "reference_library": str(
            nas_refs
        ),  # duplicate path with reference_genome_library
        "log_dir": str(tmp_path / "missing_subdir" / "logs"),
        "server_allowed_paths": [str(nas_genomes), str(nas_extra)],
    }
    monkeypatch.setattr(config, "settings", fake_settings)

    def _fake_disk_usage(path: Path) -> object:
        s = str(path)
        if "nas_mount" in s:
            return Usage(total=10 * 1024**4, used=6 * 1024**4, free=4096 * 1024**3)
        if "ssd_drive" in s:
            return Usage(total=1024**4, used=500 * 1024**3, free=250 * 1024**3)
        return Usage(total=500 * 1024**3, used=400 * 1024**3, free=80 * 1024**3)

    monkeypatch.setattr(shutil, "disk_usage", _fake_disk_usage)

    lines = env_mod.environment_lines()
    text = "\n".join(lines)

    assert "- Folders:" in lines
    assert "Folder 1 (current folder): <path>/folder-1 — 80.0 GiB free" in text
    assert "Folder 2 (output_directory): <path>/folder-2 — 250.0 GiB free" in text
    assert "Folder 3 (temp_directory): <path>/folder-3 — 250.0 GiB free" in text
    assert (
        "Folder 4 (mygenomes_library, server_allowed_paths): <path>/folder-4 — 4096.0 GiB free"
        in text
    )
    assert (
        "Folder 5 (reference_genome_library, reference_library): <path>/folder-5 — 4096.0 GiB free"
        in text
    )
    assert "Folder 6 (log_dir): <path>/folder-6 — 80.0 GiB free" in text
    assert "Folder 7 (server_allowed_paths): <path>/folder-7 — 4096.0 GiB free" in text

    # Strict redaction: no raw private folder names or paths may leak.
    for leaked in (
        "secret_user_cwd",
        "ssd_drive",
        "private_output",
        "private_tmp",
        "nas_mount",
        "family_genomes",
        "refs_folder",
        "extra_allowed",
        str(tmp_path),
    ):
        assert leaked not in text, f"raw path detail leaked: {leaked}"


def test_configured_folders_from_real_config_never_leak_package_root_suffixes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import shutil
    from collections import namedtuple

    from wgsextract_cli.core import config
    from wgsextract_cli.core.issue_report import environment as env_mod

    Usage = namedtuple("Usage", ["total", "used", "free"])

    cwd_dir = tmp_path / "wgsextract_cli" / "Family-Smith"
    work_dir = tmp_path / "nvme_cache" / "site-packages" / "Family-Jones"
    jar_dir = tmp_path / "tools_disk" / "jars_private"
    vep_dir = tmp_path / "nas_vep" / "vep_private"
    out_dir = tmp_path / "wgsextract_cli" / "Family-Smith" / "Out"
    for d in (cwd_dir, work_dir, jar_dir, vep_dir, out_dir):
        d.mkdir(parents=True)

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        "\n".join(
            [
                f"output_directory = {json.dumps(str(out_dir))}",
                f"jar_directory = {json.dumps(str(jar_dir))}",
                f"vep_cache_directory = {json.dumps(str(vep_dir))}",
                "[storage]",
                f"working_copy_dir = {json.dumps(str(work_dir))}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    def _fake_disk_usage(path: Path) -> object:
        s = str(path)
        if "nvme_cache" in s:
            return Usage(total=2 * 1024**4, used=1024**4, free=900 * 1024**3)
        if "tools_disk" in s:
            return Usage(total=500 * 1024**3, used=200 * 1024**3, free=300 * 1024**3)
        if "nas_vep" in s:
            return Usage(total=20 * 1024**4, used=5 * 1024**4, free=15000 * 1024**3)
        return Usage(total=1024**4, used=900 * 1024**3, free=120 * 1024**3)

    monkeypatch.chdir(cwd_dir)
    monkeypatch.setattr(shutil, "disk_usage", _fake_disk_usage)
    monkeypatch.setattr(issue_report, "environment_lines", env_mod.environment_lines)

    with config.scoped_config(cfg_path):
        report = issue_report.build_report(run=None, probe_tools=lambda used: {})

    combined = report.diagnostics + "\n" + report.link_diagnostics + "\n" + report.url
    assert (
        "Folder 1 (current folder): <path>/folder-1 — 120.0 GiB free"
        in report.diagnostics
    )
    assert (
        "Folder 2 (output_directory): <path>/folder-2 — 120.0 GiB free"
        in report.diagnostics
    )
    assert (
        "Folder 3 (jar_directory): <path>/folder-3 — 300.0 GiB free"
        in report.diagnostics
    )
    assert (
        "Folder 4 (vep_cache_directory): <path>/folder-4 — 15000.0 GiB free"
        in report.diagnostics
    )
    assert (
        "Folder 5 (storage.working_copy_dir): <path>/folder-5 — 900.0 GiB free"
        in report.diagnostics
    )
    for secret in (
        "Family-Smith",
        "Family-Jones",
        "jars_private",
        "vep_private",
        "nvme_cache",
        "tools_disk",
        "nas_vep",
    ):
        assert secret not in combined, f"private directory suffix leaked: {secret}"


def test_unresolved_tilde_user_folder_emits_opaque_placeholder_without_crashing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from wgsextract_cli.core import config
    from wgsextract_cli.core.issue_report import environment as env_mod

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        config,
        "settings",
        {"reference_library": "~nonexistentuser/refs"},
    )
    monkeypatch.setattr(issue_report, "environment_lines", env_mod.environment_lines)

    report = issue_report.build_report(run=None, probe_tools=lambda used: {})
    assert (
        "Folder 2 (reference_library): <path>/folder-2 — free space unavailable"
        in report.diagnostics
    )
    assert "nonexistentuser" not in report.diagnostics
    assert "nonexistentuser" not in report.url


@pytest.mark.parametrize("recorded", [None, "Unknown", "Available", "1.20"])
@pytest.mark.parametrize("present", [True, False])
def test_2969_report_distinguishes_unreported_version_from_missing_tool(
    monkeypatch, recorded, present
):
    from wgsextract_cli.core import dependencies, dependency_checks
    from wgsextract_cli.core.issue_report.environment import tool_versions

    monkeypatch.setattr(
        dependencies, "get_tool_path", lambda tool: "/bin/cnvpytor" if present else None
    )
    monkeypatch.setattr(
        dependency_checks,
        "get_tool_version",
        lambda tool: "Unknown" if present else None,
    )
    run = issue_report.RunRecord(
        "last run",
        {"command": "info", "provenance": {"tools": {"cnvpytor": recorded}}},
    )
    report = issue_report.build_report(run=run, probe_tools=tool_versions)
    now = "version not reported" if present else "not found"
    expected = f"- cnvpytor: {now}"
    if recorded == "1.20":
        expected = f"- cnvpytor: 1.20 (used by the run; installed now: {now})"
    assert (
        next(
            line
            for line in report.diagnostics.splitlines()
            if line.startswith("- cnvpytor:")
        )
        == expected
    )


@pytest.mark.parametrize("recorded", ["Unknown", "Available"])
def test_2969_legacy_unknown_is_not_a_version_mismatch(recorded):
    run = issue_report.RunRecord(
        "last run", {"command": "info", "provenance": {"tools": {"cnvpytor": recorded}}}
    )
    report = issue_report.build_report(
        run=run, probe_tools=lambda used: {"cnvpytor": "0.3.0"}
    )
    assert (
        next(
            line
            for line in report.diagnostics.splitlines()
            if line.startswith("- cnvpytor:")
        )
        == "- cnvpytor: 0.3.0"
    )


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("prefix_rows", [0, 80], ids=["first-row", "after-preview"])
def test_batch_names_collects_json_vcf_stems(tmp_path, line_ending, prefix_rows):
    import csv

    from wgsextract_cli.core.issue_report.runs import batch_names

    batch = tmp_path / "batch.csv"
    with batch.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator=line_ending)
        writer.writerow(["name", "input", "vcf"])
        for index in range(prefix_rows):
            writer.writerow([f"preceding-sample-{index}", "", "ordinary.vcf"])
        writer.writerow(
            [
                "different-sample-name",
                "",
                json.dumps(["/d/Jane_Doe.vcf.gz", "/d/a,b.vcf"]),
            ]
        )
    names = batch_names(str(batch))
    assert {"different-sample-name", "Jane_Doe", "a,b"} <= names


@pytest.mark.parametrize(
    ("count", "line_ending"),
    [(1, "\n"), (2, "\n"), (1, "\r\n")],
    ids=["comma-folder", "two-json-rows", "single-json-crlf"],
)
@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"], ids=["plain", "bom"])
def test_batch_names_collects_comma_folder_from_single_path_json(
    tmp_path, count, line_ending, encoding
):
    import csv

    from wgsextract_cli.core.issue_report.runs import batch_names

    batch = tmp_path / "batch.csv"
    with batch.open("w", encoding=encoding, newline="") as stream:
        writer = csv.writer(stream, lineterminator=line_ending)
        writer.writerow(["name", "input", "vcf"])
        for index in range(count):
            writer.writerow(
                [
                    f"renamed-{index}",
                    "",
                    json.dumps([f"/data/Doe, Jane/person-{index}.vcf"]),
                ]
            )
    names = batch_names(str(batch))
    assert "Doe, Jane" in names
    for index in range(count):
        assert f"person-{index}" in names
        assert f"renamed-{index}" in names


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        (
            'notes,other\nPrivate Person,"[""/data/Doe, Jane/secret.vcf""]"\n',
            {"Private Person", "Doe, Jane", "secret"},
        ),
        (
            "name,vcf\nanonymous,/data/secret.vcf,Private Person\n",
            {"Private Person", "secret"},
        ),
        ('name,vcf\nanonymous,"unterminated\nPrivate Person\n', {"Private Person"}),
        ("name;vcf\nPrivate Person;/data/secret.vcf\n", {"Private Person", "secret"}),
    ],
    ids=["unknown-header", "extra-field", "broken-quoting", "unsupported-delimiter"],
)
def test_batch_names_redacts_all_fields_when_parsing_is_uncertain(
    tmp_path, contents, expected
):
    from wgsextract_cli.core.issue_report.runs import batch_names

    batch = tmp_path / "uncertain.csv"
    batch.write_text(contents, encoding="utf-8")
    assert expected <= batch_names(str(batch))


def test_batch_names_keeps_whole_comma_name_and_input_cells(tmp_path):
    import re

    from wgsextract_cli.core.issue_report.runs import batch_names

    batch = tmp_path / "people.csv"
    batch.write_text('name,input\n"Doe, Jo","/data/Li, Wu.bam"\n', encoding="utf-8")
    names = batch_names(str(batch))
    assert {"Doe, Jo", "Li, Wu"} <= names
    cleaned = Redactor(sensitive=names).text(
        "Failed to process sample Doe, Jo: could not read Li, Wu.bam"
    )
    assert not re.search(r"\b(?:Doe|Jo|Li|Wu)\b", cleaned)


def test_report_reads_batch_from_config(tmp_path, monkeypatch):
    from wgsextract_cli.core.config import settings

    batch = tmp_path / "people.csv"
    batch.write_text("name,input\nKim Lee,/data/input.bam\n", encoding="utf-8")
    monkeypatch.setitem(settings, "batch_file_path", str(batch))
    record = issue_report.RunRecord(
        "last run",
        {"command": "workflow run", "provenance": {"params": {}}},
        ["ERROR Failed to process sample Kim Lee: missing input"],
    )
    report = issue_report.build_report(run=record)
    assert "Kim" not in _report_text(report)
    assert "Lee" not in _report_text(report)


@pytest.mark.parametrize("equals", [False, True], ids=["separate", "equals"])
@pytest.mark.parametrize("option", ["--batch", "--bat"])
def test_report_reads_batch_from_log_provenance(tmp_path, equals, option):
    batch = tmp_path / "people.csv"
    batch.write_text("name,input\nKim Lee,/data/input.bam\n", encoding="utf-8")
    log = tmp_path / "workflow.log"
    log.write_text(
        "ERROR Failed to process sample Kim Lee: missing input\n", encoding="utf-8"
    )
    argv = [
        "workflow",
        "run",
        *([f"{option}={batch}"] if equals else [option, str(batch)]),
    ]
    Path(f"{log}.provenance.json").write_text(
        json.dumps({"argv": argv, "status": "failed"}), encoding="utf-8"
    )
    report = api.support.build_issue_report(api.ReportIssueParams(run=log))
    assert "Kim" not in _report_text(report)
    assert "Lee" not in _report_text(report)


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        ("name|vcf\nKim Lee|/data/x.vcf\n", {"Kim Lee"}),
        ("name|vcf\n'Kim Lee'|/data/x.vcf\n", {"Kim Lee"}),
        (
            'name\tinput\nanonymous\t"unterminated\nKim Lee\tC:\\data\\Robert.bam\n',
            {"Kim Lee", "Robert"},
        ),
        (
            "name input vcf\nKim Lee /data/Robert.bam /data/variants.vcf\n",
            {"Kim Lee", "Robert"},
        ),
        ("name, input, vcf\nA, /data/a.bam\n", {"A", "/data/a.bam"}),
    ],
    ids=["pipe", "single-quotes", "broken-tsv", "space-header", "short-row"],
)
def test_batch_names_uncertain_fields_are_individually_collected(
    tmp_path, contents, expected
):
    from wgsextract_cli.core.issue_report.runs import batch_names

    batch = tmp_path / "uncertain.csv"
    batch.write_text(contents, encoding="utf-8")
    names = batch_names(str(batch))
    assert expected <= names


def test_batch_names_includes_names_beyond_old_row_limit(tmp_path):
    from wgsextract_cli.core.issue_report.runs import batch_names

    batch = tmp_path / "long.csv"
    batch.write_text(
        "name,input\n"
        + "anonymous,/data/common.bam\n" * 100_000
        + "Last Private,/data/last.bam\n",
        encoding="utf-8",
    )
    assert "Last Private" in batch_names(str(batch))


@pytest.mark.parametrize("source", ["last", "log"])
def test_batch_relative_paths_use_recorded_working_directory(
    tmp_path, monkeypatch, capfd, source
):
    origin = tmp_path / "original"
    origin.mkdir()
    other = tmp_path / "elsewhere"
    other.mkdir()
    (origin / "people.csv").write_text(
        "name,input\nKim Lee,missing.bam\n", encoding="utf-8"
    )
    log = tmp_path / "workflow.log"
    monkeypatch.chdir(origin)
    code, _, _ = _cli(
        capfd,
        "workflow",
        "run",
        "--batch",
        "people.csv",
        "--outdir",
        str(tmp_path / "out"),
        "--log-file",
        str(log),
    )
    assert code != 0
    saved = json.loads(last_run_path().read_text(encoding="utf-8"))
    assert saved.get("working_directory") == str(origin)
    metadata = json.loads(Path(f"{log}.provenance.json").read_text(encoding="utf-8"))
    assert metadata.get("working_directory") == str(origin)
    monkeypatch.chdir(other)
    report = api.support.build_issue_report(
        api.ReportIssueParams(run=log if source == "log" else None)
    )
    assert "Lee" not in _report_text(report)
    assert not report.to_dict().get("privacy_warnings")


@pytest.mark.parametrize("unavailable", ["deleted", "oversized"])
def test_unreadable_batch_warns_at_top_without_removing_evidence(
    tmp_path, capfd, unavailable
):
    batch = tmp_path / "people.csv"
    batch.write_text("name,input\nKim Lee,missing.bam\n", encoding="utf-8")
    if unavailable == "deleted":
        batch.unlink()
    else:
        batch.write_bytes(b"name,input\n" + b"\n" * 16_000_000)
    manifest = {
        "schema": "wgsextract.result/1",
        "command": "workflow run",
        "status": "failed",
        "exit_code": 1,
        "error": {"kind": "failure", "message": "Retain this error evidence"},
        "warnings": [{"code": "example", "message": "Retain this warning evidence"}],
        "provenance": {"params": {"batch": str(batch)}},
    }
    record = issue_report.RunRecord(
        "last failed run", manifest, ["ERROR Retain this log evidence"]
    )
    report = issue_report.build_report(
        run=record, description="description " * 1000, max_url_length=1000
    )
    assert report.body.startswith("> WARNING:")
    assert report.diagnostics.startswith("> WARNING:")
    assert "could not be redacted" in report.diagnostics.splitlines()[0]
    assert "before sharing" in report.diagnostics.splitlines()[0]
    assert _issue_fields(report.url)["diagnostics"].startswith("> WARNING:")
    assert "Retain this error evidence" in report.body
    assert "Retain this warning evidence" in report.body
    assert "Retain this log evidence" in report.body
    assert report.to_dict().get("privacy_warnings")
    saved = tmp_path / "failed.manifest.json"
    saved.write_text(json.dumps(manifest), encoding="utf-8")
    code, output, _ = _cli(
        capfd,
        "report-issue",
        "--run",
        str(saved),
        "--print",
        "--outdir",
        str(tmp_path / "reports"),
    )
    assert code == 0
    assert output.startswith("WARNING:")


def test_batch_duplicate_two_letter_names_are_redacted():
    cleaned = Redactor().text(
        "Batch names 'Li' and 'li' use the same output folder. Give each sample a unique name."
    )
    assert "'Li'" not in cleaned and "'li'" not in cleaned
    assert "use the same output folder" in cleaned


def test_legacy_relative_batch_does_not_trust_report_folder_namesake(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "people.csv").write_text(
        "name,input\nDifferent Person,other.bam\n", encoding="utf-8"
    )
    record = issue_report.RunRecord(
        "old run",
        {"command": "workflow run", "provenance": {"params": {"batch": "people.csv"}}},
    )
    report = issue_report.build_report(run=record)
    assert report.to_dict().get("privacy_warnings")


def test_legacy_relative_batch_collects_current_candidate_but_keeps_warning(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "people.csv").write_text(
        "name,input\nKim Lee,missing.bam\n", encoding="utf-8"
    )
    record = issue_report.RunRecord(
        "old run",
        {"command": "workflow run", "provenance": {"params": {"batch": "people.csv"}}},
        ["ERROR Batch analysis failed for sample(s): Kim Lee"],
    )
    report = issue_report.build_report(run=record)
    assert report.privacy_warnings
    assert "Lee" not in _report_text(report)


@pytest.mark.parametrize(
    ("params", "warns"),
    [
        ({"input": "/data/one.bam"}, False),
        ({"vcf_inputs": ["/data/one.vcf"]}, False),
        ({"entry": "one"}, False),
        ({}, True),
    ],
    ids=["input", "vcfs", "entry", "batch-only"],
)
def test_unused_configured_batch_does_not_warn(tmp_path, monkeypatch, params, warns):
    from wgsextract_cli.core.config import settings

    monkeypatch.setitem(settings, "batch_file_path", str(tmp_path / "absent.csv"))
    record = issue_report.RunRecord(
        "run", {"command": "workflow run", "provenance": {"params": params}}
    )
    assert bool(issue_report.build_report(run=record).privacy_warnings) is warns


def test_unused_readable_configured_batch_still_collects_names(tmp_path, monkeypatch):
    from wgsextract_cli.core.config import settings

    batch = tmp_path / "people.csv"
    batch.write_text("name,input\nKim Lee,missing.bam\n", encoding="utf-8")
    monkeypatch.setitem(settings, "batch_file_path", str(batch))
    record = issue_report.RunRecord(
        "run",
        {
            "command": "workflow run",
            "provenance": {"params": {"input": "/data/one.bam"}},
        },
        ["ERROR Earlier evidence from Kim Lee"],
    )
    report = issue_report.build_report(run=record)
    assert not report.privacy_warnings
    assert "Lee" not in _report_text(report)


@pytest.mark.parametrize("option", ["--entry", "--vcf-input"])
def test_log_single_sample_override_does_not_warn_about_configured_batch(
    tmp_path, monkeypatch, option
):
    from wgsextract_cli.core.config import settings

    monkeypatch.setitem(settings, "batch_file_path", str(tmp_path / "absent.csv"))
    log = tmp_path / "workflow.log"
    log.write_text("ERROR Missing single-sample input\n", encoding="utf-8")
    Path(f"{log}.provenance.json").write_text(
        json.dumps({"argv": ["workflow", "run", option, "one"], "status": "failed"}),
        encoding="utf-8",
    )
    report = api.support.build_issue_report(api.ReportIssueParams(run=log))
    assert not report.privacy_warnings


def test_log_only_report_redacts_working_directory_with_spaces(tmp_path, monkeypatch):
    import argparse
    import logging

    from wgsextract_cli.core.run_log import run_logging

    folder = tmp_path / "Jane Doe"
    folder.mkdir()
    log = tmp_path / "run.log"
    with monkeypatch.context() as context:
        context.chdir(folder)
        with run_logging(
            argparse.Namespace(log_file=str(log), log_dir=None, ref=None), ["inspect"]
        ):
            logging.info("Keep this diagnostic")
    Path(f"{log}.provenance.json").unlink()
    report = api.support.build_issue_report(api.ReportIssueParams(run=log))
    assert "Keep this diagnostic" in report.diagnostics
    assert "Doe" not in _report_text(report)


def test_record_last_run_keeps_unknown_working_directory_null(tmp_path, monkeypatch):
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.last_run import record_last_run
    from wgsextract_cli.core.results import CommandResult

    monkeypatch.setitem(settings, "state_directory", str(tmp_path / "state"))
    record_last_run(
        CommandResult(command="workflow run"),
        log_tail=[],
        log_file=None,
        working_directory=None,
    )
    assert (
        json.loads(last_run_path().read_text(encoding="utf-8"))["working_directory"]
        is None
    )


@pytest.mark.parametrize("vcs", [None, [], "bad", 42])
def test_m28_optional_vcs_metadata(tmp_path, monkeypatch, vcs):
    from types import SimpleNamespace

    from wgsextract_cli.core.issue_report import environment

    monkeypatch.setattr(
        environment.importlib.metadata,
        "distribution",
        lambda _: SimpleNamespace(read_text=lambda _: json.dumps({"vcs_info": vcs})),
    )
    assert environment._git_short_sha(None) == ""


@pytest.mark.parametrize("result", [None, [], "bad", 42])
def test_m28_last_run_requires_mapping(tmp_path, result):
    from wgsextract_cli.core.issue_report.runs import load_run

    path = tmp_path / "last.json"
    path.write_text(json.dumps({"schema": "wgsextract.last-run/1", "result": result}))
    with pytest.raises(api.UsageError, match="result"):
        load_run(path, commands=())


def test_m28_batch_csv_overflow_is_redacted(tmp_path):
    import csv

    from wgsextract_cli.core.issue_report.runs import batch_names

    path = tmp_path / "batch.csv"
    path.write_text("sample,input\nPrivateName," + "x" * (csv.field_size_limit() + 1))
    names = batch_names(str(path))
    assert "PrivateName" in names
    assert "PrivateName" not in Redactor(sensitive=names).text(
        "Failed to process sample PrivateName"
    )


def test_classic_full_report_preserves_diagnostics_not_result_details(
    tmp_path: Path, _this_computer: list[str]
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    path = f"/synthetic/{USER}/{SAMPLE}.bam"
    manifest = {
        "schema": "wgsextract.result/1",
        "command": "inspect",
        "error": {"message": f"Failed:\n{path}"},
        "warnings": [{"code": "fixture", "message": f"Warning {SAMPLE}"}],
        "provenance": {"argv": ["inspect", "--input", path]},
        "details": {"sequence": "not-part-of-diagnostics"},
    }
    record = tmp_path / "last.json"
    record.write_text(json.dumps(manifest), encoding="utf-8")
    request = {"run": str(record), "title": path, "description": f"Failed on {path}"}
    default = preview(request)
    full = preview({**request, "mode": "full"})
    for value in (USER, SAMPLE):
        assert value not in default["local"]
        assert value not in urllib.parse.unquote(default["url"])
    fields = _issue_fields(full["url"])
    assert fields["title"] == path
    assert fields["what-happened"] == request["description"]
    for value in (f"inspect --input {path}", f"Failed:\n{path}", f"Warning {SAMPLE}"):
        assert value in fields["diagnostics"]
        assert value in full["local"]
    assert "not-part-of-diagnostics" not in str(full)
    assert not _this_computer
    assert list(tmp_path.glob("*.md")) == []


def test_classic_progress_log_counts_carriage_returns_only_for_redaction(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    job = str(uuid4())
    record = {
        "schema": "wgsextract.job/1",
        "id": job,
        "kind": "job",
        "status": "succeeded",
        "result": {"schema": "wgsextract.result/1", "command": "inspect"},
    }
    (tmp_path / f"{job}.json").write_text(json.dumps(record), encoding="utf-8")
    lines = [f"progress {i}" for i in range(405)]
    content = "\r".join(lines)
    (tmp_path / f"{job}.log").write_bytes(content.encode("utf-8"))
    request = {"jobsDir": str(tmp_path)}

    assert content in preview({**request, "mode": "full"})["local"]
    for options, count in (({}, 40), ({"logLines": "500"}, 400)):
        local = preview({**request, **options})["local"]
        log_text = local.split("```text\n", 1)[1].split("\n```", 1)[0]
        assert log_text.splitlines() == lines[-count:]


def test_classic_full_report_keeps_log_before_both_tail_limits(
    tmp_path: Path, _this_computer: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.issue_report.classic import preview

    monkeypatch.setitem(settings, "log_dir", str(tmp_path))
    log = tmp_path / ("run-20260412T000000-" + "a" * 32 + ".log")
    meta = {
        "schema_version": 1,
        "argv": ["inspect"],
        "started_at": "2026-04-12T00:00:00Z",
        "finished_at": "2026-04-12T00:00:03Z",
    }
    Path(f"{log}.provenance.json").write_text(json.dumps(meta), encoding="utf-8")
    content = "first ``` line\n" + ("synthetic " * 80 + "\n") * 500 + "last line"
    log.write_text(content, encoding="utf-8", newline="\n")
    record = last_run_path(failed=True)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps(
            {
                "schema": "wgsextract.last-run/1",
                "log_file": str(log),
                "result": {
                    "command": "inspect",
                    "exit_code": 1,
                    "provenance": {
                        "argv": ["inspect"],
                        "started": "2026-04-12T00:00:01Z",
                        "finished": "2026-04-12T00:00:02Z",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    report = preview({"mode": "full", "lastFailed": True, "maxUrlLength": 1000})
    assert content in report["local"]
    assert "redacted" not in report["local"]
    assert "saved" not in _issue_fields(report["url"])["diagnostics"]
    assert len(report["url"]) <= 1000
    assert report["shortened"]
    assert not _this_computer


def test_classic_full_scope_and_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.issue_report.classic import preview

    monkeypatch.setitem(settings, "output_directory", "/fixture/report-output")
    monkeypatch.setitem(settings, "remote_access", {"password_hash": "never-copy"})
    monkeypatch.setitem(settings, "api_key", "never-copy")
    monkeypatch.setitem(settings, "signing_key", "never-copy")
    source = tmp_path / "fixture.bam"
    source.write_text("never-copy", encoding="utf-8")
    run = tmp_path / "last.json"
    document = {
        "schema": "wgsextract.result/1",
        "command": "inspect",
        "inputs": [{"role": "alignment", "path": str(source)}],
        "warnings": [{"code": "fixture", "message": "  original spacing  "}],
    }
    run.write_text(json.dumps(document), encoding="utf-8")
    request = {"mode": "full", "run": str(run)}
    report = preview(request)
    assert "/fixture/report-output" in report["local"]
    assert str(source) in report["local"]
    assert "  original spacing  " in report["local"]
    assert "never-copy" not in str(report)
    document["command"] = "report-issue"
    run.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot report"):
        preview(request)


@pytest.mark.parametrize("failed", [False, True])
def test_classic_saved_result_only_uses_unique_matching_job_log(
    tmp_path: Path, failed: bool
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    saved = tmp_path / ".last-results" / ("last-failed.json" if failed else "last.json")
    saved.parent.mkdir()
    jobs = state_directory() / "server" / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    result = {
        "schema": "wgsextract.result/1",
        "command": "inspect",
        "exit_code": int(failed),
        "provenance": {
            "started": "2026-04-12T00:00:00Z",
            "finished": "2026-04-12T00:00:01Z",
        },
    }
    saved.write_text(json.dumps(result), encoding="utf-8")

    def schedule(manifest: dict[str, object], text: str) -> Path:
        key = str(uuid4())
        record = {
            "schema": "wgsextract.job/1",
            "kind": "job",
            "id": key,
            "status": "failed" if failed else "succeeded",
            "result": manifest,
        }
        (jobs / f"{key}.json").write_text(json.dumps(record), encoding="utf-8")
        log = jobs / f"{key}.log"
        log.write_text(text, encoding="utf-8", newline="\n")
        return log

    content = "first\n```\n@fixture\n````\nlast"
    log = schedule(result, content)
    schedule({**result, "command": "different"}, "never-copy")
    request = {
        "run": str(saved),
        "mode": "full",
        "lastFailed": failed,
        "jobsDir": str(jobs),
    }
    full = preview(request)
    for text in (full["local"], _issue_fields(full["url"])["diagnostics"]):
        assert f"`````text\n{content}\n`````" in text
        assert "never-copy" not in text
    assert full["logStatus"] == "available"
    log.write_text(
        "start\nWGS Extract: log output truncated at 64 bytes.\n", encoding="utf-8"
    )
    assert preview(request)["logStatus"] == "partial"
    log.unlink()
    outside = tmp_path / "other.log"
    outside.write_text("never-copy", encoding="utf-8")
    log.symlink_to(outside)
    assert preview(request)["logStatus"] == "missing"
    log.unlink()
    log.write_text(content, encoding="utf-8")
    schedule(result, "ambiguous")
    missing = preview(request)
    assert missing["logStatus"] == "missing"
    assert "No verified log" in missing["local"]
    assert all(
        value not in missing["local"]
        for value in ("ambiguous", "never-copy", "@fixture")
    )


@pytest.mark.parametrize(
    "name", ["fixture.log", "explicit.txt", "run-20260412T000000-" + "f" * 32 + ".log"]
)
def test_classic_unverified_log_only_uses_disclosed_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.issue_report.classic import preview

    monkeypatch.setitem(settings, "log_dir", str(tmp_path))
    log = tmp_path / name
    log.write_text("unrelated-private-content", encoding="utf-8")
    record = last_run_path()
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps(
            {
                "schema": "wgsextract.last-run/1",
                "log_file": str(log),
                "log_tail": ["synthetic tail"],
                "result": {"command": "inspect"},
            }
        ),
        encoding="utf-8",
    )
    report = preview({"mode": "full"})
    assert report["logStatus"] == "partial"
    assert "Partial log" in report["local"] and "synthetic tail" in report["local"]
    assert "unrelated-private-content" not in str(report)


def test_classic_url_cut_closes_the_actual_log_fence() -> None:
    report = issue_report.IssueReport(
        title="fixture",
        description="",
        diagnostics="",
        link_diagnostics="`````text\n```\n@fixture\n" + "long line\n" * 1000 + "`````",
        url="",
    )
    fields = _issue_fields(
        issue_report.issue_url(report, max_length=1000, local_preview=True)
    )
    assert "\n`````\n\n_(cut" in fields["diagnostics"]


@pytest.mark.parametrize("failed", [False, True])
def test_classic_compact_result_requires_exact_projection_and_unique_run_id(
    tmp_path: Path, failed: bool
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    saved = tmp_path / ".last-results" / ("last-failed.json" if failed else "last.json")
    saved.parent.mkdir()
    directory = tmp_path / "jobs"
    directory.mkdir()
    count = 2**53 + 1
    compact = {
        "schema": "wgsextract.result/1",
        "command": "inspect",
        "run": {"id": uuid4().hex},
        "exit_code": int(failed),
        "details": {"rows": [0, {"depth": 30, "count": count}]},
    }
    original = {
        **compact,
        "details": {"rows": [0.0, {"count": count, "depth": 30.0}]},
        "warnings": [],
        "metrics": {},
        "error": None,
        "provenance": {
            "started": "2026-01-01T00:00:00Z",
            "finished": "2026-01-01T00:00:01Z",
            "argv": ["inspect", "verified-fixture.bam"],
        },
    }
    key = str(uuid4())

    def store(job_id: str, result: dict[str, object]) -> None:
        record = {
            "schema": "wgsextract.job/1",
            "kind": "job",
            "id": job_id,
            "status": "failed" if failed else "succeeded",
            "result": result,
        }
        (directory / f"{job_id}.json").write_text(json.dumps(record), encoding="utf-8")
        (directory / f"{job_id}.log").write_text("verified-log", encoding="utf-8")

    def report(
        manifest: dict[str, object], workspace: Path = directory
    ) -> dict[str, object]:
        saved.write_text(json.dumps(manifest), encoding="utf-8")
        return preview(
            {
                "run": str(saved),
                "mode": "full",
                "lastFailed": failed,
                "jobsDir": str(workspace),
            }
        )

    for nonfinite in (float("inf"), float("nan")):
        store(key, {**original, "details": [nonfinite]})
        assert report({**compact, "details": [nonfinite]})["logStatus"] == "missing"
    store(key, original)
    for rows in (
        [False, {"depth": 30, "count": count}],
        [0, {"depth": 30, "count": float(count)}],
        [0, {"depth": 30, "count": count - 1}],
        [0, {"depth": 31, "count": count}],
        [0, {"depth": 30, "count": count}, None],
        [0, {"depth": 30}],
    ):
        assert report({**compact, "details": {"rows": rows}})["logStatus"] == "missing"
    for invalid in (
        {**compact, "run": {}},
        {**compact, "run": {"id": uuid4().hex}},
        {**compact, "error": None},
        {**compact, "command": "other"},
        {**compact, "provenance": {}},
        {**compact, "exit_code": failed},
    ):
        assert report(invalid)["logStatus"] == "missing"
    assert report(compact, tmp_path / "other-workspace")["logStatus"] == "missing"
    store(key, {**original, "provenance": {}})
    assert report(compact)["logStatus"] == "missing"
    store(key, original)
    matched = report(compact)
    assert "verified-fixture.bam" in str(matched["local"])
    assert "verified-log" in str(matched["local"])
    store(str(uuid4()), original)
    assert report(compact)["logStatus"] == "missing"


@pytest.mark.parametrize(
    "problem",
    [
        "parent-link",
        "log-link",
        "sidecar-link",
        "outside",
        "wrong-command",
        "wrong-time",
        "oversized",
    ],
)
@pytest.mark.parametrize("name_second", ["20260412T000000", "20260411T235959"])
def test_classic_generated_log_requires_verified_location_and_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str, name_second: str
) -> None:
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.issue_report.classic import preview
    from wgsextract_cli.core.issue_report.classic_runs import ReportTooLarge
    from wgsextract_cli.policy import load_default_policy

    folder = tmp_path / "logs"
    folder.mkdir()
    raw = tmp_path / "source"
    raw.write_text("not-the-selected-log", encoding="utf-8")
    if problem == "parent-link":
        link = tmp_path / "redirect"
        link.symlink_to(folder, target_is_directory=True)
        folder = link
    monkeypatch.setitem(
        settings, "log_dir", str(tmp_path if problem == "outside" else folder)
    )
    log = folder / (f"run-{name_second}-" + "a" * 32 + ".log")
    if problem == "log-link":
        log.symlink_to(raw)
    else:
        log.write_text("not-the-selected-log", encoding="utf-8")
    if problem == "oversized":
        with log.open("r+b") as stream:
            stream.truncate(load_default_policy().limits.queries.max_json_bytes + 1)
    provenance = {
        "schema_version": 1,
        "argv": ["other" if problem == "wrong-command" else "inspect"],
        "started_at": "2026-04-12T00:00:00Z",
        "finished_at": "2026-04-12T00:00:01Z"
        if problem == "wrong-time"
        else "2026-04-12T00:00:03Z",
    }
    sidecar = Path(f"{log}.provenance.json")
    if problem == "sidecar-link":
        sidecar.symlink_to(tmp_path / "metadata.json")
        sidecar = tmp_path / "metadata.json"
    sidecar.write_text(json.dumps(provenance), encoding="utf-8")
    recorded = last_run_path()
    recorded.parent.mkdir(parents=True, exist_ok=True)
    recorded.write_text(
        json.dumps(
            {
                "schema": "wgsextract.last-run/1",
                "log_file": str(log),
                "log_tail": ["tail-only"],
                "result": {
                    "command": "inspect",
                    "provenance": {
                        "argv": ["inspect"],
                        "started": "2026-04-12T00:00:01Z",
                        "finished": "2026-04-12T00:00:02Z",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    if problem == "oversized":
        with pytest.raises(ReportTooLarge):
            preview({"mode": "full"})
        return
    report = preview({"mode": "full"})
    assert report["logStatus"] == "partial"
    assert "tail-only" in report["local"] and "not-the-selected-log" not in str(report)


def _classic_recency_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: bool
) -> tuple[Path, Path]:
    from wgsextract_cli.core.config import settings

    state = tmp_path / "parent" / "state"
    state.mkdir(parents=True)
    monkeypatch.setitem(settings, "state_directory", str(state))
    recorded = last_run_path(failed=failed)
    recorded.write_text(
        json.dumps(
            {
                "schema": "wgsextract.last-run/1",
                "result": {
                    "schema": "wgsextract.result/1",
                    "command": "inspect",
                    "exit_code": int(failed),
                },
            }
        ),
        encoding="utf-8",
    )
    jobs = tmp_path / "scheduler"
    jobs.mkdir()
    key = str(uuid4())
    job = jobs / f"{key}.json"
    job.write_text(
        json.dumps(
            {
                "schema": "wgsextract.job/1",
                "kind": "job",
                "id": key,
                "status": "failed" if failed else "succeeded",
                "result": {
                    "schema": "wgsextract.result/1",
                    "command": "reads align",
                    "exit_code": int(failed),
                },
            }
        ),
        encoding="utf-8",
    )
    os.utime(job, (100, 100))
    os.utime(recorded, (200, 200))
    return recorded, job


@pytest.mark.parametrize("mode", ["redacted", "full"])
@pytest.mark.parametrize("failed", [False, True])
def test_classic_recency_uses_scheduler_only_for_newer_job_or_absent_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, failed: bool
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    recorded, job = _classic_recency_sources(tmp_path, monkeypatch, failed)
    request = {"mode": mode, "lastFailed": failed, "jobsDir": str(job.parent)}
    assert "wgsextract inspect" in preview(request)["local"]
    os.utime(job, (300, 300))
    assert "wgsextract reads align" in preview(request)["local"]
    os.utime(job, (100, 100))
    recorded.unlink()
    assert "wgsextract reads align" in preview(request)["local"]
    recorded.parent.rmdir()
    assert "wgsextract reads align" in preview(request)["local"]


@pytest.mark.parametrize("mode", ["redacted", "full"])
@pytest.mark.parametrize(
    "problem",
    [
        "linked-ancestor",
        "retargeted-ancestor",
        "relative",
        "linked-file",
        "denied",
        "vanished",
        "malformed",
        "bad-result",
        "unrecorded",
    ],
)
def test_classic_unknown_recency_refuses_scheduler_substitution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, problem: str
) -> None:
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.issue_report.classic import preview
    from wgsextract_cli.core.pinned_folder import PinnedFolder

    recorded, job = _classic_recency_sources(tmp_path, monkeypatch, True)
    request = {"mode": mode, "lastFailed": True, "jobsDir": str(job.parent)}
    if problem in {"linked-ancestor", "retargeted-ancestor"}:
        ancestor = recorded.parent.parent
        target = ancestor.rename(tmp_path / "original")
        ancestor.symlink_to(target, target_is_directory=True)
        if problem == "retargeted-ancestor":
            ancestor.unlink()
            empty = tmp_path / "replacement"
            empty.mkdir()
            ancestor.symlink_to(empty, target_is_directory=True)
    elif problem == "relative":
        monkeypatch.chdir(tmp_path)
        monkeypatch.setitem(
            settings, "state_directory", str(recorded.parent.relative_to(tmp_path))
        )
    elif problem == "linked-file":
        recorded.symlink_to(recorded.rename(tmp_path / "original.json"))
    elif problem in {"denied", "vanished"}:
        original_open = PinnedFolder.open

        def refuse(folder: PinnedFolder, name: str, flags: int) -> int:
            if name == recorded.name:
                raise PermissionError if problem == "denied" else FileNotFoundError
            return original_open(folder, name, flags)

        monkeypatch.setattr(PinnedFolder, "open", refuse)
    elif problem == "malformed":
        recorded.write_text("{", encoding="utf-8")
    else:
        result = {} if problem == "bad-result" else {"command": "report-issue"}
        recorded.write_text(
            json.dumps({"schema": "wgsextract.last-run/1", "result": result}),
            encoding="utf-8",
        )
    for modified in (100, 300):
        os.utime(job, (modified, modified))
        with pytest.raises(ValueError, match="Last run unavailable"):
            preview(request)


@pytest.mark.parametrize("source", ["scheduler", "cli"])
@pytest.mark.parametrize("status", ["partial", "missing"])
def test_classic_redacted_preview_preserves_log_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, status: str
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    recorded, job = _classic_recency_sources(tmp_path, monkeypatch, False)
    if source == "scheduler":
        recorded.unlink()
        if status == "partial":
            job.with_suffix(".log").write_text(
                "WGS Extract: log output truncated\nretained output", encoding="utf-8"
            )
    elif status == "partial":
        record = json.loads(recorded.read_text(encoding="utf-8"))
        record["log_tail"] = ["retained output"]
        recorded.write_text(json.dumps(record), encoding="utf-8")
    assert preview({"jobsDir": str(job.parent)})["logStatus"] == status


@pytest.mark.parametrize("status", ["cancelled", "interrupted"])
@pytest.mark.parametrize("has_result", [False, True])
@pytest.mark.parametrize("mode", ["redacted", "full"])
def test_classic_latest_terminal_job_and_failed_only_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    has_result: bool,
    mode: str,
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    _, older = _classic_recency_sources(tmp_path, monkeypatch, True)
    key = str(uuid4())
    terminal = {
        "schema": "wgsextract.job/1",
        "kind": "job",
        "id": key,
        "status": status,
        "started": "2026-04-12T00:00:00Z",
        "op": "coverage",
        "exit_code": 130,
        "error": {"message": "Stopped before completion"},
    }
    if has_result:
        terminal["result"] = {
            "schema": "wgsextract.result/1",
            "command": "coverage",
            "status": status,
            "exit_code": 130,
        }
    job = older.parent / f"{key}.json"
    job.write_text(json.dumps(terminal), encoding="utf-8")
    job.with_suffix(".log").write_text("terminal retained output", encoding="utf-8")
    request = {"jobsDir": str(job.parent), "mode": mode}
    report = preview(request)
    assert "wgsextract coverage" in report["local"]
    assert f"Result: {status}" in report["local"]
    assert "terminal retained output" in report["local"]
    assert "wgsextract inspect" in preview({**request, "lastFailed": True})["local"]


@pytest.mark.parametrize("status", ["cancelled", "interrupted"])
@pytest.mark.parametrize("compact", [False, True])
def test_classic_saved_terminal_job_matches_retained_log(
    tmp_path: Path, status: str, compact: bool
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    key = str(uuid4())
    result = {
        "schema": "wgsextract.result/1",
        "command": "coverage",
        "status": status,
        "exit_code": 130,
        "run": {"id": uuid4().hex},
        "provenance": {
            "started": "2026-04-12T00:00:00Z",
            "finished": "2026-04-12T00:00:01Z",
        },
    }
    job = {
        "schema": "wgsextract.job/1",
        "kind": "job",
        "id": key,
        "status": status,
        "started": "2026-04-12T00:00:00Z",
        "result": result,
    }
    (tmp_path / f"{key}.json").write_text(json.dumps(job), encoding="utf-8")
    (tmp_path / f"{key}.log").write_text("matched terminal output", encoding="utf-8")
    manifest = tmp_path / "saved.json"
    if compact:
        del result["provenance"]
    manifest.write_text(json.dumps(result), encoding="utf-8")
    request = {"run": str(manifest), "jobsDir": str(tmp_path), "mode": "full"}
    report = preview(request)
    assert report["logStatus"] == "available"
    assert "matched terminal output" in report["local"]
    assert preview({**request, "lastFailed": True})["logStatus"] == "missing"


@pytest.mark.parametrize("failed", [False, True])
def test_classic_redacted_saved_result_reports_missing_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: bool
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    _, job = _classic_recency_sources(tmp_path, monkeypatch, failed)
    record = json.loads(job.read_text(encoding="utf-8"))
    record["result"]["provenance"] = {
        "started": "2026-04-12T00:00:00Z",
        "finished": "2026-04-12T00:00:01Z",
    }
    job.write_text(json.dumps(record), encoding="utf-8")
    job.with_suffix(".log").write_text("selected retained output", encoding="utf-8")
    saved = tmp_path / ("last-failed.json" if failed else "last.json")
    saved.write_text(json.dumps(record["result"]), encoding="utf-8")
    request = {"run": str(saved), "jobsDir": str(job.parent), "lastFailed": failed}
    assert preview({**request, "mode": "full"})["logStatus"] == "available"
    report = preview(request)
    assert report["logStatus"] == "missing"
    assert "wgsextract reads align" in report["local"]
    # Redacted saved-result content remains unchanged: no retained log is read.
    assert "selected retained output" not in str(report)
    assert "No verified log" not in report["local"]


@pytest.mark.parametrize("mode", ["redacted", "full"])
@pytest.mark.parametrize(
    ("name_second", "verified"),
    [
        ("20260412T000000", True),
        ("20260411T235959", True),
        ("20260411T235958", False),
        ("20260412T000001", False),
    ],
)
def test_classic_generated_log_accepts_existing_second_boundary_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    name_second: str,
    verified: bool,
) -> None:
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.issue_report.classic import preview

    monkeypatch.setitem(settings, "log_dir", str(tmp_path))
    log = tmp_path / f"run-{name_second}-{'a' * 32}.log"
    log.write_text("verified retained output", encoding="utf-8")
    log.with_suffix(".log.provenance.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "argv": ["inspect"],
                "started_at": "2026-04-12T00:00:00.000001+00:00",
                "finished_at": "2026-04-12T00:00:03+00:00",
            }
        ),
        encoding="utf-8",
    )
    recorded = last_run_path()
    recorded.parent.mkdir(parents=True, exist_ok=True)
    recorded.write_text(
        json.dumps(
            {
                "schema": "wgsextract.last-run/1",
                "log_file": str(log),
                "log_tail": ["tail-only"],
                "result": {
                    "command": "inspect",
                    "provenance": {
                        "argv": ["inspect"],
                        "started": "2026-04-12T00:00:01+00:00",
                        "finished": "2026-04-12T00:00:02+00:00",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    report = preview({"mode": mode})
    assert report["logStatus"] == ("available" if verified else "partial")
    assert ("verified retained output" in report["local"]) == verified
    assert ("tail-only" in report["local"]) != verified


@pytest.mark.parametrize("mode", ["redacted", "full"])
@pytest.mark.parametrize("status", ["cancelled", "interrupted"])
@pytest.mark.parametrize("started", [None, ""])
def test_classic_latest_run_skips_terminal_job_that_never_started(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    status: str,
    started: str | None,
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    recorded, older = _classic_recency_sources(tmp_path, monkeypatch, True)
    recorded.unlink()
    key = str(uuid4())
    job = {
        "schema": "wgsextract.job/1",
        "kind": "job",
        "id": key,
        "status": status,
        "op": "coverage",
        "error": {"message": "Stopped before it started"},
    }
    if started is not None:
        job["started"] = started
    (older.parent / f"{key}.json").write_text(json.dumps(job), encoding="utf-8")
    (older.parent / f"{key}.log").write_text("completion note only", encoding="utf-8")
    report = preview({"jobsDir": str(older.parent), "mode": mode})
    assert "wgsextract reads align" in report["local"]
    assert "coverage" not in report["local"]
    assert "completion note only" not in report["local"]


@pytest.mark.parametrize("status", ["failed", "cancelled", "interrupted"])
@pytest.mark.parametrize("exit_code", [None, 0])
def test_classic_missing_result_exit_code_fallback_is_failed_only(
    tmp_path: Path, status: str, exit_code: int | None
) -> None:
    from wgsextract_cli.core.issue_report.classic import preview

    key = str(uuid4())
    job = {
        "schema": "wgsextract.job/1",
        "kind": "job",
        "id": key,
        "status": status,
        "op": "coverage",
        "started": "2026-04-12T00:00:00Z",
    }
    if exit_code is not None:
        job["exit_code"] = exit_code
    (tmp_path / f"{key}.json").write_text(json.dumps(job), encoding="utf-8")
    report = preview({"jobsDir": str(tmp_path), "mode": "full"})
    expected = 1 if status == "failed" else exit_code
    assert f"Result: {status} (exit code {expected})" in report["local"]
    title = _issue_fields(report["url"])["title"]
    if status == "failed":
        assert title == "coverage failed (exit code 1)"
    else:
        assert title == "Problem with 'coverage'"
