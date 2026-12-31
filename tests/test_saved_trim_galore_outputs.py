"""Saved CLI fastp run-token naming; no new pair inference or API naming rule."""

import gzip
import json
import random
from pathlib import Path

import pytest
import tomli_w

from tests.cli_helpers import run_cli
from tests.htslib_helpers import needs_tools, write_read_pairs


def saved_reads(root, delivery, name, first, second, *, seed, pairs, reverse=False):
    sequence = "".join(random.Random(seed).choices("ACGT", k=2000))
    r1, r2 = delivery / first, delivery / second
    write_read_pairs(sequence, r1, r2, range(0, pairs * 100, 100))
    for path in (r1, r2):
        # The shared text writer uses CRLF on Windows; fastp emits LF. Keep
        # synthetic input bytes deterministic without relaxing output checks.
        payload = path.read_bytes().replace(b"\r\n", b"\n")
        path.write_bytes(gzip.compress(payload) if path.suffix == ".gz" else payload)
    selected = (r2, r1) if reverse else (r1, r2)
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "genome-config.toml").write_text(
        tomli_w.dumps(
            {
                "fastq_r1": str(selected[0]),
                "fastq_r2": str(selected[1]),
                "entry": {"name": name, "kind": "genome"},
            }
        ),
        encoding="utf-8",
    )
    return selected


@pytest.mark.parametrize("extension", [".fq", ".fq.gz"])
@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_saved_reads_writes_lf_fixture_bytes(tmp_path, monkeypatch, extension, newline):
    payloads = (b"@p0\nACGT\n+\nIIII\n", b"@p0\nTGCA\n+\nIIII\n")

    def write_platform_read_pairs(genome, r1, r2, starts):
        for path, payload in zip((r1, r2), payloads, strict=True):
            path.write_bytes(payload.replace(b"\n", newline))

    # Exercise both text-writer outputs on every host, without changing the
    # shared writer or normalizing any fastp output/assertion.
    monkeypatch.setattr(f"{__name__}.write_read_pairs", write_platform_read_pairs)
    selected = saved_reads(
        tmp_path / "library",
        tmp_path,
        "Sample",
        "sample_1_val_1" + extension,
        "sample_2_val_2" + extension,
        seed=3233,
        pairs=1,
    )
    for path, expected in zip(selected, payloads, strict=True):
        actual = path.read_bytes()
        if extension.endswith(".gz"):
            actual = gzip.decompress(actual)
        assert actual == expected


def run_saved_fastp(settings, name, flags, selected, pairs):
    code, stdout, stderr = run_cli(
        [
            "--config",
            str(settings),
            "qc",
            "fastp",
            "--genome",
            name,
            "--threads",
            "1",
            *flags,
            "--json",
        ]
    )
    assert code == 0, (stdout, stderr)
    result = json.loads(stdout)
    inputs = {item["role"]: Path(item["path"]) for item in result["inputs"]}
    assert inputs["fastq_r1"] == selected[0]
    assert inputs["fastq_r2"] == selected[1]
    roles = {
        "trimmed_fastq_r1",
        "trimmed_fastq_r2",
        "fastp_report_json",
        "fastp_report_html",
    }
    outputs = {
        item["role"]: Path(item["path"])
        for item in result["outputs"]
        if item["role"] in roles
    }
    assert outputs.keys() == roles
    for role, source in zip(
        ("trimmed_fastq_r1", "trimmed_fastq_r2"), selected, strict=True
    ):
        expected = source.read_bytes()
        if source.suffix == ".gz":
            expected = gzip.decompress(expected)
        # These high-quality, non-overlapping synthetic reads need no trimming.
        assert gzip.decompress(outputs[role].read_bytes()) == expected
    report = json.loads(outputs["fastp_report_json"].read_text(encoding="utf-8"))
    assert report["summary"]["before_filtering"]["total_reads"] == 2 * pairs
    assert report["summary"]["after_filtering"]["total_reads"] == 2 * pairs
    assert outputs["fastp_report_html"].stat().st_size > 0
    outputs["manifest"] = Path(result["manifest"])
    manifest = json.loads(outputs["manifest"].read_text(encoding="utf-8"))
    assert manifest["inputs"] == result["inputs"]
    return outputs


@needs_tools("fastp")
@pytest.mark.parametrize(
    "destination,extension,chunk,reverse",
    [
        pytest.param("chosen", ".fq", "", False, id="chosen-fq"),
        pytest.param("default", ".fastq.gz", "", True, id="default-gz-reversed"),
        pytest.param("configured", ".fq.gz", "_001", False, id="configured-chunk"),
        pytest.param("chosen", ".fastq", "_001", True, id="chosen-chunk-reversed"),
    ],
)
def test_saved_fastp_preserves_first_run_after_second_publication(
    tmp_path, destination, extension, chunk, reverse
):
    root = tmp_path / "library"
    delivery = tmp_path / "delivery"
    delivery.mkdir()
    selections = [
        saved_reads(
            root,
            delivery,
            name,
            f"run.{run}.sample_1{chunk}_val_1{extension}",
            f"run.{run}.sample_2{chunk}_val_2{extension}",
            seed=seed,
            pairs=pairs,
            reverse=reverse,
        )
        for name, run, seed, pairs in (
            ("RunA", "R1", 3233, 15),
            ("RunB", "R2", 3234, 12),
        )
    ]
    originals = {path: path.read_bytes() for pair in selections for path in pair}
    out = delivery / "WGSEv6" if destination == "default" else tmp_path / "out"
    config = {
        "mygenomes_library": str(root),
        "state_directory": str(tmp_path / "state"),
    }
    if destination == "configured":
        config["output_directory"] = str(out)
    settings = tmp_path / "config.toml"
    settings.write_text(tomli_w.dumps(config), encoding="utf-8")
    flags = ["--outdir", str(out)] if destination == "chosen" else []

    first = run_saved_fastp(settings, "RunA", flags, selections[0], 15)
    before_second = {role: path.read_bytes() for role, path in first.items()}
    second = run_saved_fastp(settings, "RunB", flags, selections[1], 12)

    # Capture actual first-run paths, not proposed names: on base both commands
    # succeed, then this assertion exposes replacement of RunA by RunB.
    for role, path in first.items():
        assert path.read_bytes() == before_second[role], (
            f"RunB replaced RunA's {role}: {path}"
        )
    assert set(first.values()).isdisjoint(second.values())
    reports = out / "reports" if destination == "default" else out
    for run, outputs in (("R1", first), ("R2", second)):
        stem = f"run.{run}.sample{chunk}_val_1"
        assert outputs == {
            "trimmed_fastq_r1": out / f"{stem}_fp_1.fastq.gz",
            "trimmed_fastq_r2": out / f"{stem}_fp_2.fastq.gz",
            "fastp_report_json": reports / f"{stem}_fastp.json",
            "fastp_report_html": reports / f"{stem}_fastp.html",
            "manifest": out / "manifests" / f"{stem}_fastp.manifest.json",
        }
    for path, content in originals.items():
        assert path.read_bytes() == content


@needs_tools("fastp")
@pytest.mark.parametrize(
    "first,second,stem",
    [
        pytest.param(
            "sample_1_val_1", "sample_2_val_2", "sample_1_val", id="ordinary-numeric"
        ),
        pytest.param(
            "sample_R1_val_1", "sample_R2_val_2", "sample_val_1", id="explicit-mates"
        ),
        pytest.param(
            "run.R1.rep_1_val_1",
            "run.R1.rep_1_val_2",
            "run.R1.rep_1_val",
            id="literal-pair",
        ),
        pytest.param(
            "run.R1.sample_1_val_2",
            "run.R1.sample_2_val_1",
            "run.sample_1_val_2",
            id="mismatched-repeat",
        ),
        pytest.param(
            "run.R1_1_val_1", "run.R1_2_val_2", "run_1_val_1", id="adjacent-chunk"
        ),
    ],
)
def test_saved_fastp_preserves_names_outside_run_token_exception(
    tmp_path, first, second, stem
):
    root = tmp_path / "library"
    delivery = tmp_path / "delivery"
    delivery.mkdir()
    selected = saved_reads(
        root,
        delivery,
        "Sample",
        first + ".fq.gz",
        second + ".fq.gz",
        seed=3233,
        pairs=15,
    )
    settings = tmp_path / "config.toml"
    settings.write_text(
        tomli_w.dumps(
            {"mygenomes_library": str(root), "state_directory": str(tmp_path / "state")}
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    outputs = run_saved_fastp(settings, "Sample", ["--outdir", str(out)], selected, 15)
    assert outputs == {
        "trimmed_fastq_r1": out / f"{stem}_fp_1.fastq.gz",
        "trimmed_fastq_r2": out / f"{stem}_fp_2.fastq.gz",
        "fastp_report_json": out / f"{stem}_fastp.json",
        "fastp_report_html": out / f"{stem}_fastp.html",
        "manifest": out / "manifests" / f"{stem}_fastp.manifest.json",
    }
