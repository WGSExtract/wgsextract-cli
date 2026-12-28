"""Sample workspaces: a fact is detected once and then read back, a changed
file is detected again, the user's override wins downstream, and a corrupt,
older or newer wgsextract.sample.toml degrades gracefully."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout, suppress
from pathlib import Path
from unittest.mock import patch

import jsonschema
import pytest
import tomli_w

from tests.htslib_helpers import needs_htslib
from tests.session_probe_cache import install_session_probe_cache
from tests.sex_fixtures import distributed_alignment
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import install_cached_build_parser
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.commands.inspect import metrics
from wgsextract_cli.core import genotype_qc, sample_workspace, sex_inference
from wgsextract_cli.core.alignment.sequencing import input_platform
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.sample_ploidy import sex_samples_args
from wgsextract_cli.core.sample_workspace import (
    WORKSPACE_FILE,
    SampleWorkspace,
    active_workspace,
)
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

LENGTHS = {"chr1": 1000, "chr7": 1000, "chrX": 1000, "chrY": 1000}
MALE = {"chr1": 20, "chr7": 20, "chrX": 10, "chrY": 4}
FEMALE = {"chr1": 20, "chr7": 20, "chrX": 20}
QUAL = "I" * 50

_SAMPLED_DEPTH_MEM: dict[str, dict[str, tuple[float, float]]] = {}


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle)
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


@pytest.fixture(autouse=True)
def _fast_workspace_hooks(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    install_cached_build_parser(monkeypatch)
    install_session_probe_cache(monkeypatch, tmp_path_factory)

    cache_dir = shared_basetemp_cache(tmp_path_factory, "sample-workspace-sex-depth")
    real_sampled_depth = sex_inference.sampled_depth

    def cached_sampled_depth(
        alignment: str,
        contigs: dict[str, tuple[str, int]],
        *,
        reference: str | None = None,
        output=None,
    ) -> dict[str, tuple[float, float]]:
        bam_path = Path(alignment)
        bai_path = Path(f"{alignment}.bai")
        if (
            output is not None
            or reference is not None
            or not bam_path.is_file()
            or not bai_path.is_file()
        ):
            return real_sampled_depth(
                alignment, contigs, reference=reference, output=output
            )
        bam_bytes = bam_path.read_bytes()
        bai_bytes = bai_path.read_bytes()
        hasher = hashlib.sha256()
        hasher.update(f"{len(bam_bytes)}:".encode("ascii"))
        hasher.update(bam_bytes)
        hasher.update(f":{len(bai_bytes)}:".encode("ascii"))
        hasher.update(bai_bytes)
        hasher.update(b":")
        hasher.update(
            json.dumps(sorted(contigs.items()), separators=(",", ":")).encode("utf-8")
        )
        key = hasher.hexdigest()
        hit = _SAMPLED_DEPTH_MEM.get(key)
        if hit is not None:
            return dict(hit)
        entry = cache_dir / f"{key}.json"
        if entry.is_file():
            try:
                raw = json.loads(entry.read_text(encoding="utf-8"))
                hit = {k: (float(v[0]), float(v[1])) for k, v in raw.items()}
                _SAMPLED_DEPTH_MEM[key] = hit
                return dict(hit)
            except (OSError, ValueError, TypeError):
                pass
        result = real_sampled_depth(
            alignment, contigs, reference=reference, output=output
        )
        _SAMPLED_DEPTH_MEM[key] = dict(result)
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not entry.is_file():
                _atomic_write_json(entry, {k: [v[0], v[1]] for k, v in result.items()})
        return dict(result)

    monkeypatch.setattr(sex_inference, "sampled_depth", cached_sampled_depth)


@pytest.fixture(scope="module")
def seqs():
    return {}


def _bam(seqs, path: Path, counts: dict[str, int]) -> str:
    return distributed_alignment(
        path,
        x_depth=counts.get("chrX", 0) // 5,
        y_depth=2 if counts.get("chrY", 0) else 0,
        auto_depth=counts.get("chr7", 0) // 5,
    )


@pytest.fixture
def folder(tmp_path):
    """A genome folder, as the genome library creates."""
    (tmp_path / "genome-config.toml").write_text("", encoding="utf-8")
    return tmp_path


def _cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    code = 0
    with redirect_stdout(out):
        try:
            main(argv)
        except SystemExit as e:
            code = int(e.code or 0)
    return code, out.getvalue()


@needs_htslib
def test_sex_is_detected_once_then_read_back(seqs, folder):
    bam = _bam(seqs, folder / "s.bam", MALE)
    assert metrics.sample_sex(bam) == "Male"
    Path(bam + ".bai").unlink()
    assert metrics.sample_sex(bam) == "Male"

    fact = SampleWorkspace(folder).detected("sex", bam)
    assert fact is not None and fact.value == "Male"
    assert (fact.method, fact.confidence, fact.file) == (
        "GRCh37/38 sampled non-PAR depth / autosomal depth (screening)",
        "medium",
        "s.bam",
    )
    assert fact.by and fact.by.startswith("wgsextract ") and fact.at


@needs_htslib
def test_a_replaced_file_is_detected_again(seqs, folder):
    bam = _bam(seqs, folder / "s.bam", MALE)
    assert metrics.sample_sex(bam) == "Male"
    # Realigned into the same name, now a different sample's reads.
    _bam(seqs, folder / "s.bam", FEMALE)
    assert metrics.sample_sex(bam) == "Female"
    assert SampleWorkspace(folder).detected("sex", bam).value == "Female"


@needs_htslib
def test_a_genome_run_uses_its_folder_for_inputs_kept_elsewhere(seqs, tmp_path):
    genome, elsewhere = tmp_path / "genome", tmp_path / "reads"
    genome.mkdir()
    elsewhere.mkdir()
    bam = _bam(seqs, elsewhere / "s.bam", MALE)
    with active_workspace(genome, [bam]):
        metrics.sample_sex(bam)
        Path(bam + ".bai").unlink()
        metrics.sample_sex(bam)
    assert SampleWorkspace(genome).detected("sex", bam).file == str(Path(bam))
    assert not (elsewhere / WORKSPACE_FILE).exists()


@needs_htslib
def test_override_wins_and_changes_the_ploidy_bcftools_gets(seqs, folder):
    bam = _bam(seqs, folder / "s.bam", FEMALE)
    assert metrics.sample_sex(bam) == "Female"
    with sex_samples_args(bam, str(folder), ["--ploidy", "GRCh38"]) as args:
        assert args == []

    code, _ = _cli("library", "facts", "set", "--input", bam, "--sex", "m")
    assert code == 0
    Path(bam + ".bai").unlink()
    with sex_samples_args(bam, str(folder), ["--ploidy", "GRCh38"]) as args:
        assert args[0] == "--samples-file"
        assert Path(args[1]).read_text(encoding="utf-8").endswith("\tM\n")

    code, out = _cli("--json", "library", "facts", "show", "--input", bam)
    shown = json.loads(out)["details"]
    assert shown["effective"]["sex"] == {
        "name": "sex",
        "value": "Male",
        "source": "override",
    }
    # The detected call is still on record, for comparison.
    assert shown["files"]["s.bam"]["facts"]["sex"]["value"] == "Female"

    assert (
        _cli("library", "facts", "unset", "--workspace", str(folder), "--sex")[0] == 0
    )
    assert metrics.sample_sex(bam) == "Female"


@needs_htslib
def test_platform_override(seqs, folder):
    bam = _bam(seqs, folder / "s.bam", FEMALE)
    assert input_platform(bam) == "illumina"
    recorded = SampleWorkspace(folder).detected("platform", bam)
    assert recorded.method == "first read name pattern"
    api.library.facts_set(
        api.LibraryFactsSetParams(input=Path(bam), platform="nanopore")
    )
    assert input_platform(bam) == "ont"
    # A platform is a file's: setting one without the file is refused.
    with pytest.raises(api.CommandFailed, match="--input"):
        api.library.facts_set(
            api.LibraryFactsSetParams(workspace=folder, platform="ont")
        )


@needs_htslib
def test_info_records_what_later_commands_read(seqs, folder):
    bam = _bam(seqs, folder / "s.bam", MALE)
    assert _cli("inspect", "--detailed", "--input", bam)[0] == 0
    workspace = SampleWorkspace(folder)
    facts = workspace.describe(bam)["files"]["s.bam"]["facts"]
    assert {"sex", "platform", "read_length", "mean_coverage"} <= set(facts)
    assert facts["sex"]["by"].endswith(" inspect")

    # Without info's own cache, the sex comes from the workspace alone.
    (folder / "WGSEv6" / "manifests" / "s.bam.wgse_info.json").unlink()
    assert metrics.sample_sex(bam) == "Male"
    first = genotype_qc.target_depths(bam, str(folder))
    with patch.object(genotype_qc, "_counted_depths", side_effect=AssertionError):
        again = genotype_qc.target_depths(bam, str(folder))
    assert first and again and again[0] == pytest.approx(first[0], abs=0.01)
    assert again[1].startswith(WORKSPACE_FILE)

    raw = sample_workspace.tomllib.loads(
        (folder / WORKSPACE_FILE).read_text(encoding="utf-8")
    )
    jsonschema.validate(raw, sample_workspace.load_schema())
    # A mean of mixed-length reads, as from long or trimmed reads.
    raw["detected"]["s.bam"]["read_length"]["value"] = 149.5
    jsonschema.validate(raw, sample_workspace.load_schema())


@needs_htslib
def test_a_report_on_another_thread_does_not_pause_info_recording(seqs, folder):
    """#824: read-only API calls run concurrently, and ref status pausing fact
    recording (process-wide before) made an overlapping info record nothing."""
    import threading

    bam = _bam(seqs, folder / "s.bam", MALE)
    paused, done = threading.Event(), threading.Event()

    def report() -> None:
        with sample_workspace.recording_paused():
            paused.set()
            done.wait(60)

    other = threading.Thread(target=report)
    other.start()
    try:
        assert paused.wait(60)
        api.inspect.inspect(api.InspectParams(input=Path(bam), outdir=folder))
    finally:
        done.set()
        other.join()
    facts = SampleWorkspace(folder).describe(bam)["files"]["s.bam"]["facts"]
    assert "platform" in facts


def test_typed_sample_schema_preserves_version_one_extensions(folder):
    """The typed spec must not close extension keys accepted by sample/1."""
    reads = folder / "s.bam"
    reads.write_bytes(b"workspace fingerprint input")
    workspace = SampleWorkspace(folder)
    workspace.set_overrides({"platform": "ont"}, reads)
    workspace.record("read_length", reads, 149.5, method="reads", confidence="high")
    workspace.record_output(
        folder / "manifests" / "run.manifest.json", "info", "cancelled"
    )
    raw = sample_workspace.tomllib.loads(workspace.path.read_text(encoding="utf-8"))
    raw["future_top_level"] = {"nested": [1, "kept"]}
    raw["detected"]["s.bam"]["future_fact"] = {
        **raw["detected"]["s.bam"]["read_length"],
        "value": {"future_value": True},
        "future_metadata": "kept",
    }
    raw["outputs"]["manifests/run.manifest.json"]["future_metadata"] = "kept"
    schema = sample_workspace.load_schema()
    jsonschema.validate(raw, schema)

    workspace.path.write_text(sample_workspace.render(raw), encoding="utf-8")
    (folder / "manifests").mkdir(exist_ok=True)
    (folder / "manifests" / "run.manifest.json").write_text("{}", encoding="utf-8")
    workspace.record("sex", reads, "Male", method="reads", confidence="high")
    workspace.set_overrides({"platform": "nanopore"}, reads)
    workspace.record_output(folder / "manifests" / "next.manifest.json", "info", "ok")
    retained = sample_workspace.tomllib.loads(
        workspace.path.read_text(encoding="utf-8")
    )
    assert retained["future_top_level"] == raw["future_top_level"]
    assert (
        retained["detected"]["s.bam"]["future_fact"]
        == raw["detected"]["s.bam"]["future_fact"]
    )
    assert (
        retained["outputs"]["manifests/run.manifest.json"]["future_metadata"] == "kept"
    )
    jsonschema.validate(retained, schema)

    raw["override"]["s.bam"]["future_override"] = "not an allowed fact"
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(raw, schema)
    del raw["override"]["s.bam"]["future_override"]
    raw["detected"]["s.bam"]["read_length"]["value"] = -0.5
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(raw, schema)


def test_typed_sample_schema_does_not_ship_stale_contracts():
    prev_sys_path = list(sys.path)
    try:
        from scripts import gen_output_schemas
    finally:
        sys.path[:] = prev_sys_path

    with patch.object(sys, "argv", ["gen_output_schemas.py", "--check"]):
        gen_output_schemas.main()


def test_depths_missing_a_target_are_estimated_again(folder):
    # A CRAM read without its index can't tell which targets some reads are on.
    reads = folder / "s.cram"
    reads.write_bytes(b"reads")
    partial = {"autosomes": 30.0, "chrX": 15.0}
    with patch.object(
        genotype_qc, "_counted_depths", return_value=(partial, "CRAM containers")
    ) as estimate:
        assert genotype_qc.target_depths(str(reads))[0] == partial
        assert genotype_qc.target_depths(str(reads))[0] == partial
    assert estimate.call_count == 2


def test_sample_commands_need_neither_the_reads_nor_the_output_folder(folder):
    reads = folder / "s.bam"
    reads.write_bytes(b"not a BAM")
    blocked = folder / "a-file"
    blocked.write_text("", encoding="utf-8")
    code, out = _cli(
        "library",
        "facts",
        "set",
        "--input",
        str(reads),
        "--outdir",
        str(blocked / "out"),
        "--sex",
        "female",
    )
    assert code == 0, out
    shown = api.library.facts_show(api.LibraryFactsShowParams(input=reads))
    assert shown.details["overrides"] == {"sex": "Female"}


def test_api_set_show_unset(folder):
    reads = folder / "s.bam"
    reads.write_bytes(b"reads")
    res = api.library.facts_set(
        api.LibraryFactsSetParams(input=reads, sex="f", platform="hifi")
    )
    assert res.details["overrides"] == {"sex": "Female"}
    assert res.details["files"]["s.bam"]["overrides"]["values"] == {
        "platform": "pacbio"
    }
    assert {k: v["value"] for k, v in res.details["effective"].items()} == {
        "sex": "Female",
        "platform": "pacbio",
    }
    api.library.facts_unset(api.LibraryFactsUnsetParams(workspace=folder, sex=True))
    shown = api.library.facts_show(api.LibraryFactsShowParams(input=reads)).details
    assert shown["overrides"] == {}
    assert {k: v["value"] for k, v in shown["effective"].items()} == {
        "platform": "pacbio"
    }
    api.library.facts_unset(api.LibraryFactsUnsetParams(input=reads, platform=True))
    raw = sample_workspace.tomllib.loads(
        (folder / WORKSPACE_FILE).read_text(encoding="utf-8")
    )
    assert "override" not in raw
    with pytest.raises(api.UsageError):
        api.LibraryFactsSetParams(workspace=folder, sex="unknown")
    with pytest.raises(api.UsageError):
        api.LibraryFactsShowParams()


@pytest.mark.parametrize(
    "text",
    [
        "schema = [unterminated\n",
        'schema = "wgsextract.sample/2"\n[override]\nsex = "Male"\n',
        'schema = "something.else/1"\n',
        'schema = "wgsextract.sample/1"\ndetected = "broken"\n',
        'schema = "wgsextract.sample/1"\n[outputs]\n"x.manifest.json" = 1\n',
    ],
    ids=["corrupt", "newer", "foreign", "detected-not-a-table", "bad-output"],
)
@needs_htslib
def test_unusable_workspace_is_ignored_and_left_alone(seqs, folder, text, caplog):
    (folder / WORKSPACE_FILE).write_text(text, encoding="utf-8")
    bam = _bam(seqs, folder / "s.bam", FEMALE)
    assert metrics.sample_sex(bam) == "Female"
    assert metrics.sample_sex(bam) == "Female"
    assert (folder / WORKSPACE_FILE).read_text(encoding="utf-8") == text
    assert f"Ignoring {folder / WORKSPACE_FILE}" in caplog.text
    code, _ = _cli(
        "library", "facts", "set", "--workspace", str(folder), "--sex", "Male"
    )
    assert code == 1
    assert (folder / WORKSPACE_FILE).read_text(encoding="utf-8") == text


@needs_htslib
def test_older_workspace_keeps_overrides_and_redetects(seqs, folder):
    bam = _bam(seqs, folder / "s.bam", FEMALE)
    fp = sample_workspace.file_fingerprint(bam)
    (folder / WORKSPACE_FILE).write_text(
        '[override]\nplatform = "ont"\n'
        f'[detected."s.bam"]\nfingerprint = "{fp}"\n'
        '[detected."s.bam".sex]\nvalue = "Male"\nversion = 2\n',
        encoding="utf-8",
    )
    assert metrics.sample_sex(bam) == "Female"
    raw = sample_workspace.tomllib.loads(
        (folder / WORKSPACE_FILE).read_text(encoding="utf-8")
    )
    assert raw["schema"] == sample_workspace.SCHEMA_ID
    assert raw["override"] == {"platform": "ont"}
    assert raw["detected"]["s.bam"]["sex"]["value"] == "Female"


@needs_htslib
def test_a_fact_from_an_older_detector_is_shown_but_not_used(seqs, folder):
    bam = _bam(seqs, folder / "s.bam", FEMALE)
    fp = sample_workspace.file_fingerprint(bam)
    (folder / WORKSPACE_FILE).write_text(
        f'schema = "{sample_workspace.SCHEMA_ID}"\n'
        f'[detected."s.bam"]\nfingerprint = "{fp}"\n'
        '[detected."s.bam".sex]\nvalue = "Male"\nmethod = "old"\n'
        'confidence = "high"\nversion = 1\nby = "wgsextract 0.1"\n'
        'at = "2020-01-01T00:00:00+00:00"\n',
        encoding="utf-8",
    )
    details = api.library.facts_show(
        api.LibraryFactsShowParams(input=Path(bam))
    ).details
    assert "sex" not in details["effective"]
    assert details["files"]["s.bam"]["facts"]["sex"]["value"] == "Male"
    assert metrics.sample_sex(bam) == "Female"


@needs_htslib
def test_invalid_override_is_ignored(seqs, folder, caplog):
    (folder / WORKSPACE_FILE).write_text(
        f'schema = "{sample_workspace.SCHEMA_ID}"\n[override]\nsex = "Robot"\n',
        encoding="utf-8",
    )
    bam = _bam(seqs, folder / "s.bam", MALE)
    assert metrics.sample_sex(bam) == "Male"
    assert "ignoring override" in caplog.text


@needs_htslib
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX folder permissions")
def test_read_only_folder_never_fails_a_command(seqs, folder):
    bam = _bam(seqs, folder / "s.bam", MALE)
    folder.chmod(0o555)
    try:
        assert metrics.sample_sex(bam) == "Male"
    finally:
        folder.chmod(0o755)
    assert not (folder / WORKSPACE_FILE).exists()


@needs_htslib
def test_inputs_outside_sample_folders_are_not_recorded(seqs, tmp_path):
    bam = _bam(seqs, tmp_path / "s.bam", MALE)
    assert metrics.sample_sex(bam) == "Male"
    Path(bam + ".bai").unlink()
    assert metrics.sample_sex(bam) == "Unknown"
    assert not (tmp_path / WORKSPACE_FILE).exists()


@needs_htslib
def test_an_override_in_a_shared_folder_is_for_that_file_alone(seqs, tmp_path):
    # Downloads: two people's BAMs side by side.
    dad = _bam(seqs, tmp_path / "dad.bam", MALE)
    mom = _bam(seqs, tmp_path / "mom.bam", FEMALE)
    code, out = _cli(
        "library", "facts", "set", "--input", mom, "--sex", "f", "--platform", "ont"
    )
    assert code == 0, out
    assert (metrics.sample_sex(mom), input_platform(mom)) == ("Female", "ont")
    assert (metrics.sample_sex(dad), input_platform(dad)) == ("Male", "illumina")

    # A folder-wide sex, written by hand, isn't trusted here either.
    raw = sample_workspace.tomllib.loads(
        (tmp_path / WORKSPACE_FILE).read_text(encoding="utf-8")
    )
    assert set(raw["override"]) == {"mom.bam"}
    jsonschema.validate(raw, sample_workspace.load_schema())
    raw["override"]["sex"] = "Female"
    (tmp_path / WORKSPACE_FILE).write_text(tomli_w.dumps(raw), encoding="utf-8")
    assert metrics.sample_sex(dad) == "Male"

    # Nor is mom's override, once her file is replaced by other reads.
    _bam(seqs, tmp_path / "mom.bam", MALE)
    assert metrics.sample_sex(mom) == "Male"
    assert input_platform(mom) == "illumina"


def test_a_sex_override_outside_a_genome_folder_needs_the_file(tmp_path):
    with pytest.raises(api.CommandFailed, match="isn't a genome folder"):
        api.library.facts_set(api.LibraryFactsSetParams(workspace=tmp_path, sex="m"))


@needs_htslib
def test_an_override_the_reads_contradict_is_warned_about(seqs, folder):
    """#1726: the override and detected sex stay out of the warning log."""
    bam = _bam(seqs, folder / "s.bam", FEMALE)
    api.library.facts_set(
        api.LibraryFactsSetParams(input=Path(bam), sex="male", platform="ont")
    )
    out = folder / "out"
    code, text = _cli(
        "--json",
        "reads",
        "extract",
        "--region",
        "y",
        "--input",
        bam,
        "--outdir",
        str(out),
    )
    assert code == 0, text
    warnings = {w["code"]: w for w in json.loads(text)["warnings"]}
    assert warnings["sex_override_differs"]["details"] == {
        "file": "s.bam",
        "detected": "Female",
        "override": "Male",
    }
    manifest = json.loads(
        next(out.glob("manifests/*.manifest.json")).read_text(encoding="utf-8")
    )
    assert "sex_override_differs" in {w["code"] for w in manifest["warnings"]}

    # Once detected, the fact is read back, not detected again, but still
    # checked (in a later run).
    later = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json
import sys
from wgsextract_cli.commands.inspect.metrics import sample_sex
from wgsextract_cli.core.alignment.sequencing import input_platform
from wgsextract_cli.core.results import CommandResult, collecting

result = CommandResult(command="call small")
with collecting(result):
    sex = sample_sex(sys.argv[1])
    platform = input_platform(sys.argv[1])
print(json.dumps([sex, platform, [w.code for w in result.warnings]]))
""",
            bam,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    sex, platform, warnings = json.loads(later.stdout)
    assert (sex, platform) == ("Male", "ont")
    assert "reads disagree with a sex override" in later.stderr
    assert all(value not in later.stderr for value in ("Female", "Male", "s.bam"))
    assert set(warnings) == {
        "sex_override_differs",
        "platform_override_differs",
    }
    res = api.library.facts_show(api.LibraryFactsShowParams(input=Path(bam)))
    assert res.details["files"]["s.bam"]["facts"]["sex"]["value"] == "Female"


def test_library_facts_genome_vcf_only_and_external_bam(tmp_path: Path):
    """#2181: `library facts [--genome ID]` resolves the genome folder as the
    workspace for both VCF-only and external-BAM entries."""
    library = tmp_path / "mygenomes"
    vcf_entry = library / "VCFOnly"
    vcf_entry.mkdir(parents=True)
    (vcf_entry / "sample.vcf.gz").write_bytes(b"vcf")
    (vcf_entry / "genome-config.toml").write_text(
        'vcf = "sample.vcf.gz"\n', encoding="utf-8"
    )

    ext_dir = tmp_path / "external_lab"
    ext_dir.mkdir()
    ext_bam = ext_dir / "ext.bam"
    ext_bam.write_bytes(b"not a real bam")
    ext_entry = library / "ExtBam"
    ext_entry.mkdir(parents=True)
    (ext_entry / "genome-config.toml").write_text(
        f'alignment = "{ext_bam.as_posix()}"\n', encoding="utf-8"
    )

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")

    # VCF-only entry: `library facts show --genome VCFOnly` succeeds without needing an alignment.
    code, out = _cli(
        "--config",
        str(cfg),
        "--json",
        "library",
        "facts",
        "show",
        "--genome",
        "VCFOnly",
    )
    assert code == 0, out
    details = json.loads(out)["details"]
    assert details["genome_folder"] is True
    assert Path(details["path"]).parent.resolve() == vcf_entry.resolve()

    # External-BAM entry: `library facts set --genome ExtBam --sex Female` writes
    # folder-wide override inside the genome folder, never beside the external BAM,
    # while resolving `alignment` as the entry's effective input file.
    code, out = _cli(
        "--config",
        str(cfg),
        "--json",
        "library",
        "facts",
        "set",
        "--genome",
        "ExtBam",
        "--sex",
        "Female",
    )
    assert code == 0, out
    details = json.loads(out)["details"]
    assert details["genome_folder"] is True
    assert Path(details["path"]).parent.resolve() == ext_entry.resolve()
    assert Path(details["file"]).resolve() == ext_bam.resolve()
    assert details["overrides"]["sex"] == "Female"
    assert (ext_entry / WORKSPACE_FILE).is_file()
    assert not (ext_dir / WORKSPACE_FILE).exists()


def test_sample_diagnostics_are_scoped_to_result_and_workspace(tmp_path, caplog):
    from wgsextract_cli.core import sample_context
    from wgsextract_cli.core.results import CommandResult, collecting

    files = []
    for folder in (tmp_path / "first", tmp_path / "second"):
        folder.mkdir()
        file = folder / "sample.bam"
        file.write_bytes(b"reads")
        SampleWorkspace(folder).set_overrides({"sex": "Male"}, file)
        files.append(file)
    caplog.set_level("INFO")
    for _ in range(2):
        result = CommandResult(command="inspect")
        with collecting(result):
            for file in files:
                for _ in range(2):
                    sample_context.known("sex", file)
                    sample_context.check_override("sex", file, "Female")
        assert len(result.warnings) == 2
    assert sum("Sex: Male" in record.message for record in caplog.records) == 4


def test_workspace_retries_after_transient_lock_timeout(tmp_path, monkeypatch):
    from wgsextract_cli.core import file_lock
    from wgsextract_cli.core.file_lock import exclusive_lock

    def immediate_lock(path, timeout=30, **kwargs):
        return exclusive_lock(path, timeout=0, **kwargs)

    monkeypatch.setattr(file_lock, "exclusive_lock", immediate_lock)

    file = tmp_path / "sample.bam"
    file.write_bytes(b"reads")
    workspace = SampleWorkspace(tmp_path)
    with exclusive_lock(tmp_path / f".{WORKSPACE_FILE}"):
        assert not workspace.record(
            "sex", file, "Male", method="test", confidence="high"
        )
    assert workspace.record("sex", file, "Male", method="test", confidence="high")
    assert workspace.fact("sex", file).value == "Male"
