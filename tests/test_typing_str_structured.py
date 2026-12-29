"""The #1286 repeat table, catalog selection and personal-report contract."""

import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_tools, write_fasta
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.test_genotyping_commands import EH_RESULT, HG38, SEQ, bam, fake_tools, pair
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.cli import dispatch
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.main import main

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL: Any = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _load_pysam() -> Any:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        with _PYSAM_LOCK:
            if _PYSAM_MOD is _PYSAM_SENTINEL:
                try:
                    import pysam as mod
                except ImportError:  # pragma: no cover - Windows/minimal fallback
                    mod = None
                _PYSAM_MOD = mod
    return _PYSAM_MOD


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, (str, os.PathLike)):
        return False
    raw_cwd = os.fspath(cwd)
    if not isinstance(raw_cwd, str) or not raw_cwd:
        return False
    candidate = Path(raw_cwd)
    try:
        return candidate.is_dir() and candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


pytestmark = [needs_tools("samtools"), pytest.mark.usefixtures("reuse_tool_versions")]


def _resolve_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _run_str_samtools_query(
    cmd: Sequence[Any],
    *,
    pysam_mod: Any,
    samtools_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    if pysam_mod is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    if any(not isinstance(item, (str, os.PathLike)) for item in cmd[1:]):
        return None
    if not _matches_tool(exe, samtools_expected, path_env):
        return None
    args = [str(item) for item in cmd[1:]]
    sub = args[0]

    # samtools view -H <bam>
    if sub == "view" and len(args) == 3 and args[1] == "-H":
        target = args[2]
        if (
            not target
            or target.startswith("-")
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
        ):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.AlignmentFile(target, "rb") as af:
                    return (0, str(af.header), "")
            except (OSError, ValueError):
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # samtools quickcheck [-v] -u [--] <bam>
    if sub == "quickcheck" and args[-1].lower().endswith(".bam"):
        flags = args[1:-1]
        target = args[-1]
        if (
            flags in (["-u"], ["-u", "--"], ["-v", "-u"], ["-v", "-u", "--"])
            and target
            and not target.startswith("-")
            and Path(target).is_file()
        ):
            pysam_flags = [f for f in flags if f != "--"]
            with _PYSAM_LOCK:
                try:
                    pysam_mod.quickcheck(*pysam_flags, target)
                    return (0, "", "")
                except (pysam_mod.SamtoolsError, OSError, ValueError):
                    return None

    # samtools head -h 0 -n 1 [-- | --reference <ref>] <bam>
    if sub == "head" and (
        (len(args) == 7 and args[1:6] == ["-h", "0", "-n", "1", "--"])
        or (len(args) == 8 and args[1:6] == ["-h", "0", "-n", "1", "--reference"])
    ):
        ref_path: str | None = args[6] if len(args) == 8 else None
        target = args[-1]
        if (
            not target
            or target.startswith("-")
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
            or (
                ref_path is not None
                and (
                    not ref_path
                    or ref_path.startswith("-")
                    or not Path(ref_path).is_file()
                )
            )
        ):
            return None
        open_kwargs = {"reference_filename": ref_path} if ref_path is not None else {}
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.AlignmentFile(target, "rb", **open_kwargs) as af:
                    first = next(iter(af), None)
                    return (
                        0,
                        f"{first.to_string()}\n" if first is not None else "",
                        "",
                    )
            except (OSError, ValueError):
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # samtools view -F 0xF04 -q 20 -T <ref> <bam> <region>
    if (
        sub == "view"
        and len(args) == 9
        and args[1:6] == ["-F", "0xF04", "-q", "20", "-T"]
    ):
        ref_path, target, region = args[6], args[7], args[8]
        if (
            not ref_path
            or ref_path.startswith("-")
            or not Path(ref_path).is_file()
            or not target
            or target.startswith("-")
            or not target.lower().endswith(".bam")
            or not region
            or region.startswith("-")
            or not Path(target).is_file()
            or not (
                Path(f"{target}.bai").is_file()
                or Path(target).with_suffix(".bai").is_file()
            )
        ):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.AlignmentFile(
                    target, "rb", reference_filename=ref_path
                ) as af:
                    chrom = region.split(":", 1)[0]
                    if chrom not in af.references:
                        return (0, "", "")
                    lines = [
                        f"{seg.to_string()}\n"
                        for seg in af.fetch(region=region)
                        if not (seg.flag & 0xF04) and seg.mapping_quality >= 20
                    ]
                    return (0, "".join(lines), "")
            except (OSError, ValueError):
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # samtools coverage -H ... <bam>
    if (
        sub == "coverage"
        and len(args) >= 3
        and "-H" in args[1:-1]
        and "--" not in args[1:]
        and "-o" not in args[1:]
    ):
        target = args[-1]
        if (
            not target
            or target.startswith("-")
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
            or not (
                Path(f"{target}.bai").is_file()
                or Path(target).with_suffix(".bai").is_file()
            )
        ):
            return None
        with _PYSAM_LOCK:
            try:
                return (0, str(pysam_mod.coverage(*args[1:])), "")
            except (pysam_mod.SamtoolsError, OSError, ValueError):
                return None

    # samtools faidx <fasta>
    if sub == "faidx" and len(args) == 2:
        target = args[1]
        if not target or target.startswith("-") or not Path(target).is_file():
            return None
        with _PYSAM_LOCK:
            try:
                pysam_mod.faidx(target)
                return (0, "", "")
            except (pysam_mod.SamtoolsError, OSError, ValueError):
                return None

    return None


def _install_fast_str_queries(monkeypatch: pytest.MonkeyPatch) -> Any | None:
    pysam_mod = _load_pysam()
    if pysam_mod is None:
        return None
    samtools_expected = _resolve_tool("samtools")
    if samtools_expected is None:
        return None
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: Any,
        key: str,
        command: Any,
        *,
        new_group: bool = True,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            factory in (None, subprocess.Popen)
            and isinstance(command, Sequence)
            and not isinstance(command, (str, bytes))
            and command
            and isinstance(command[0], str)
        ):
            stdin = kwargs.get("stdin")
            env = kwargs.get("env")
            if (
                _same_cwd(kwargs.get("cwd"))
                and stdin in (None, subprocess.DEVNULL)
                and isinstance(env, Mapping)
                and isinstance(env.get("PATH"), str)
            ):
                handled = _run_str_samtools_query(
                    command,
                    pysam_mod=pysam_mod,
                    samtools_expected=samtools_expected,
                    path_env=env["PATH"],
                )
                if handled is not None:
                    rc, out_text, err_text = handled
                    text_mode = bool(
                        kwargs.get("text")
                        or kwargs.get("universal_newlines")
                        or kwargs.get("encoding") is not None
                    )
                    out_stream, out_data = _deliver_stream(
                        kwargs.get("stdout"),
                        out_text,
                        text=text_mode,
                        fallback_stream=sys.stdout,
                    )
                    err_stream, err_data = _deliver_stream(
                        kwargs.get("stderr"),
                        err_text,
                        text=text_mode,
                        fallback_stream=sys.stderr,
                    )
                    return _CompletedProcess(
                        [str(item) for item in command],
                        rc,
                        stdout=out_stream,
                        stderr=err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return prev_spawn(
            self, key, command, new_group=new_group, factory=factory, **kwargs
        )

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    return _spawn


@pytest.fixture(autouse=True)
def _fast_str_structured_tools(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    hook = _install_fast_str_queries(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


@pytest.fixture(autouse=True)
def fixture_callers_on_windows(monkeypatch):
    if sys.platform != "win32":
        return
    verify_platform = dispatch.verify_platform_support

    def verify(args):
        if args.command != "health" or args.health_cmd != "repeats":
            verify_platform(args)

    # The real STR callers are unavailable; these use fixture executables.
    monkeypatch.setattr(dispatch, "verify_platform_support", verify)


def _cached_sample_inputs(tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    resolved = _resolve_tool("samtools")
    if resolved is None:
        return None
    reads = pair("p", "chr1", 1000)
    contigs = {**HG38, "chr4": 190_214_555, "chr9": 138_394_717}
    key_material = json.dumps(
        {
            "reads": reads,
            "contigs": contigs,
            "ref_len": 3000,
            "samtools": f"{resolved}:{file_stamp(resolved)}",
        },
        sort_keys=True,
    ).encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()[:16]
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, "typing-str-sample")
    entry = cache_root / digest
    ready = entry / ".ready"
    if ready.is_file() and (entry / "s.bam").is_file() and (entry / "ref.fa").is_file():
        return entry
    cache_root.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if (
            ready.is_file()
            and (entry / "s.bam").is_file()
            and (entry / "ref.fa").is_file()
        ):
            return entry
        if entry.exists():
            shutil.rmtree(entry)
        entry.mkdir(parents=True)
        try:
            bam(entry / "s.bam", reads, contigs=contigs)
            write_fasta(entry / "ref.fa", {"chr1": "A" * 3000})
            ready.touch()
        except BaseException:
            with suppress(FileNotFoundError):
                shutil.rmtree(entry)
            raise
    return entry


@pytest.fixture
def sample(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory):
    cached = _cached_sample_inputs(tmp_path_factory)
    if cached is not None:
        bam_dst = tmp_path / "s.bam"
        ref_dst = tmp_path / "ref.fa"
        shutil.copy2(cached / "s.bam", bam_dst)
        shutil.copy2(cached / "s.bam.bai", tmp_path / "s.bam.bai")
        shutil.copy2(cached / "ref.fa", ref_dst)
        if (cached / "ref.fa.fai").is_file():
            shutil.copy2(cached / "ref.fa.fai", tmp_path / "ref.fa.fai")
        return [
            "-i",
            str(bam_dst),
            "--ref",
            str(ref_dst),
            "--sex",
            "male",
            "--threads",
            "1",
        ]
    path = bam(
        tmp_path / "s.bam",
        pair("p", "chr1", 1000),
        contigs={**HG38, "chr4": 190_214_555, "chr9": 138_394_717},
    )
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 3000})
    return ["-i", path, "--ref", str(ref), "--sex", "male", "--threads", "1"]


def _manifest(out):
    [path] = out.glob("manifests/*.manifest.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _output(result, role):
    [file] = [row["path"] for row in result["outputs"] if row["role"] == role]
    return Path(file)


def _assert_parity(tsv_path, file, manifest):
    pq = pytest.importorskip("pyarrow.parquet")
    pa = pytest.importorskip("pyarrow")
    result = manifest["details"]["repeat_calls"]
    arrow = pq.read_table(file)
    assert arrow.to_pylist() == result
    for name in ("allele_1", "allele_2", "ci_2_high", "allele_2_reads"):
        assert pa.types.is_int64(arrow.schema.field(name).type)
    assert pa.types.is_float64(arrow.schema.field("coverage").type)
    with tsv_path.open(encoding="utf-8") as stream:
        tsv = list(csv.DictReader(stream, delimiter="\t"))
    assert len(tsv) == len(result)
    for text, typed in zip(tsv, result, strict=True):
        assert text.keys() == typed.keys()
        for key, value in typed.items():
            if value is None:
                assert text[key] == (
                    "-" if key in {"normal_max", "pathogenic_min"} else ""
                )
            elif isinstance(value, (int, float)):
                assert float(text[key]) == value
            else:
                assert text[key] == value
    return arrow.schema.metadata


def test_1286_expansionhunter_uses_selected_catalog_and_preserves_alleles(
    tmp_path, sample, monkeypatch, capsys
):
    template = tmp_path / "caller.json"
    template.write_text(json.dumps(EH_RESULT), encoding="utf-8")
    catalog = tmp_path / "another_workspace" / "catalog.json"
    catalog.parent.mkdir()
    rows = [
        {"LocusId": "HTT", "VariantId": ["HTT", "HTT_CCG"],
         "ReferenceRegion": ["chr4:3074876-3074933", "chr4:3074939-3074966"],
         "LocusStructure": "(AGC)*CAACAG(CCG)*"},
        {"LocusId": "DIP2B"},
        {"LocusId": "FMR1"},
        {"LocusId": "DMPK", "LocusStructure": "(CTG)*"},
        {"LocusId": "RFC1", "LocusStructure": "(AAAAG)*"},
    ]  # fmt: skip
    catalog.write_text(json.dumps(rows), encoding="utf-8")
    fake_tools(
        monkeypatch,
        tmp_path,
        {
            "ExpansionHunter": f"""
selected = json.loads(pathlib.Path(opt("--variant-catalog")).read_text())
original = json.loads(pathlib.Path({str(template)!r}).read_text())
calls = original["LocusResults"]
result = {{row["LocusId"]: calls[row["LocusId"]] for row in selected if row["LocusId"] in calls}}
prefix = opt("--output-prefix")
pathlib.Path(prefix + ".json").write_text(json.dumps({{"LocusResults": result, "Catalog": selected}}))
pathlib.Path(prefix + ".vcf").write_text("##fileformat=VCFv4.2\\n")
"""
        },
    )
    out = tmp_path / "results"
    base = [*sample, "-o", str(out), "--catalog", str(catalog)]
    main(["health", "repeats", *base])
    original_manifest = _manifest(out)
    uncalled = next(
        row
        for row in original_manifest["details"]["repeat_calls"]
        if row["locus"] == "RFC1"
    )
    assert (uncalled["status"], uncalled["allele_1"], uncalled["coverage"]) == (
        "no call",
        None,
        3.0,
    )
    original_tsv = _output(original_manifest, "repeat_summary")
    original_contents = original_tsv.read_text(encoding="utf-8")
    opts = [*base, "--loci", "FMR1, HTT,FMR1,DMPK,RFC1"]
    capsys.readouterr()
    main(["health", "repeats", *opts, "--json"])
    tsv_manifest = json.loads(capsys.readouterr().out)
    native = json.loads(
        _output(tsv_manifest, "expansionhunter_report").read_text(encoding="utf-8")
    )
    tsv = _output(tsv_manifest, "repeat_summary")
    assert tsv != original_tsv
    assert original_tsv.read_text(encoding="utf-8") == original_contents
    assert Path(original_manifest["manifest"]).is_file()
    canonical_htt = {**rows[0], "LocusStructure": "(CAG)*CAACAG(CCG)*"}
    assert native["Catalog"] == [canonical_htt, rows[2], rows[3], rows[4]]
    alleles = {row["locus"]: row for row in tsv_manifest["details"]["repeat_calls"]}
    assert alleles["HTT"]["allele_1"] == 19 and alleles["HTT"]["allele_2"] == 42
    assert (alleles["HTT"]["ci_2_low"], alleles["HTT"]["ci_2_high"]) == (39, 45)
    assert alleles["FMR1"]["allele_1"] == 30 and alleles["FMR1"]["allele_2"] is None
    assert alleles["FMR1"]["status"] == "normal"
    assert alleles["HTT_CCG"]["allele_2"] == 10
    assert alleles["HTT_CCG"]["pathogenic_min"] is None
    assert alleles["DMPK"]["status"] == "no call"
    assert alleles["DMPK"]["allele_1"] is None
    assert alleles["RFC1"]["status"] == "no call"
    assert alleles["RFC1"]["coverage"] == 3.0
    assert set(alleles) == {"HTT", "HTT_CCG", "FMR1", "DMPK", "RFC1"}

    report_dir = tmp_path / "report"
    main(["report", "make", "-i", sample[1], "--outdir", str(report_dir)])
    report = json.loads(
        (report_dir / "s_personal_report.json").read_text(encoding="utf-8")
    )
    section = report["sections"]["repeat_expansions"]
    assert "1 flagged, 0 unconfirmed, 1 normal, 1 unclassified" in section["summary"]
    [finding] = section["findings"]
    assert finding["label"] == "HTT (flagged)"
    assert "19/42 repeat units" in finding["value"]

    other = tmp_path / "other_report"
    main(["report", "make", "--workspace", str(catalog.parent), "--results", str(out),
          "--outdir", str(other)])  # fmt: skip
    [other_report] = other.glob("*_personal_report.json")
    assert (
        json.loads(other_report.read_text(encoding="utf-8"))["sections"][
            "repeat_expansions"
        ]["status"]
        == "not_run"
    )

    pytest.importorskip("pyarrow")
    capsys.readouterr()
    parquet_out = tmp_path / "parquet"
    parquet_opts = [str(parquet_out) if item == str(out) else item for item in opts]
    main(["health", "repeats", *parquet_opts, "--format", "parquet", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert (
        result["details"]
        == tsv_manifest["details"]
        == _manifest(parquet_out)["details"]
    )
    metadata = _assert_parity(tsv, _output(result, "repeat_summary"), result)
    assert metadata[b"command"] == b"health repeats"
    assert metadata[b"reference_build"] == b"hg38"
    assert metadata[b"input_fingerprint"]
    assert metadata[b"input_2_fingerprint"]
    assert {"repeat_summary", "expansionhunter_report", "repeat_calls"} <= {
        row["role"] for row in result["outputs"]
    }


@pytest.mark.parametrize("caller", ["expansionhunter", "longtr", "strkit"])
def test_1286_unknown_locus_is_rejected_before_running_caller(tmp_path, sample, caller):
    catalog = tmp_path / (
        "catalog.json" if caller == "expansionhunter" else "catalog.bed"
    )
    catalog.write_text(
        {
            "expansionhunter": '[{"LocusId":"HTT"}]',
            "longtr": "chr1\t1001\t1060\tCAG\tHTT\n",
            "strkit": "chr1\t1000\t1060\tMOTIF=CAG;ID=HTT\n",
        }[caller],
        encoding="utf-8",
    )
    out = tmp_path / "results"
    with pytest.raises(UsageError, match="Unknown.*MISSING"):
        run_wgsextract(
            "health", "repeats", *sample, "-o", str(out), "--catalog",
            str(catalog), "--caller", caller, "--loci", "HTT,MISSING",
        )  # fmt: skip
    assert not list(out.glob("s.str*"))


def _longtr_fixture_script():
    vcf_header = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=3000>\n"
        "##contig=<ID=chr9,length=138394717>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\ts\n"
    )
    longtr_header = vcf_header.splitlines(keepends=True)
    longtr_header[-1:-1] = [
        f'##{kind}=<ID={field},Number=1,Type={type_},Description="{field}">\n'
        for kind, field, type_ in (
            ("INFO", "START", "Integer"), ("INFO", "END", "Integer"),
            ("INFO", "MOTIF", "String"), ("INFO", "PERIOD", "Integer"),
            ("FORMAT", "GB", "String"), ("FORMAT", "DP", "Integer"),
            ("FORMAT", "MALLREADS", "String"),
        )
    ]  # fmt: skip
    return f"""
vcf = {"".join(longtr_header)!r}
for row in pathlib.Path(opt("--regions")).read_text().splitlines():
    chrom, start, end, motif, *names = row.split("\\t")
    name = names[0] if names else "."
    # FXN has 6 reference units. Other fixtures use tracts of 20 or 21.
    short, long = (9, 162) if name == "FXN" else (-33, 120)
    vcf += f"{{chrom}}\\t{{start}}\\t{{name}}\\tA\\tC\\t.\\tPASS\\tSTART={{start}};END={{end}};MOTIF={{motif}};PERIOD=3\\tGB:DP:MALLREADS\\t{{short}}|{{long}}:28:{{short}}|27;{{long}}|1\\n"
subprocess.run(["bcftools", "view", "-Oz", "-o", opt("--tr-vcf")], input=vcf, text=True, check=True)
"""


@pytest.mark.parametrize("caller", ["longtr", "strkit"])
@needs_tools("bcftools")
def test_1286_unnamed_bed_loci_keep_distinct_region_ids(
    tmp_path, sample, monkeypatch, capsys, caller
):
    catalog = tmp_path / "anonymous.bed"
    if caller == "longtr":
        catalog.write_text(
            "chr1\t1001\t1060\tCAG\nchr1\t1201\t1263\tGAA\n", encoding="utf-8"
        )
        tools = {"LongTR": _longtr_fixture_script()}
    else:
        catalog.write_text(
            "chr1\t1000\t1060\tCAG\nchr1\t1200\t1263\tMOTIF=GAA\n", encoding="utf-8"
        )
        tools = {
            "strkit": """
calls = []
for i, row in enumerate(pathlib.Path(opt("--loci")).read_text().splitlines(), 1):
    chrom, start, end, motif = row.split("\\t")
    calls.append({"locus_id": f"locus{i}", "contig": chrom, "start": int(start),
                  "end": int(end), "motif": motif.removeprefix("MOTIF="),
                  "call": [8 + i, 59 + i]})
pathlib.Path(opt("--json")).write_text(json.dumps({"results": calls}))
pathlib.Path(opt("--vcf")).write_text("##fileformat=VCFv4.2\\n")
"""
        }
    fake_tools(monkeypatch, tmp_path, tools)
    out = tmp_path / "results"
    args = [
        "health", "repeats", *sample, "-o", str(out), "--catalog", str(catalog),
        "--caller", caller, "--json",
    ]  # fmt: skip
    main(args)
    result = json.loads(capsys.readouterr().out)
    expected = [("chr1:1000-1060", 9, 60), ("chr1:1200-1263", 10, 61)]

    def sizes(result):
        return [
            (row["locus"], row["allele_1"], row["allele_2"])
            for row in result["details"]["repeat_calls"]
        ]

    assert sizes(result) == sizes(_manifest(out)) == expected
    tsv = _output(result, "repeat_summary")
    with tsv.open(encoding="utf-8") as stream:
        assert [
            (row["locus"], int(row["allele_1"]), int(row["allele_2"]))
            for row in csv.DictReader(stream, delimiter="\t")
        ] == expected

    pytest.importorskip("pyarrow")
    main([*args, "--format", "parquet"])
    result = json.loads(capsys.readouterr().out)
    assert sizes(result) == expected
    _assert_parity(tsv, _output(result, "repeat_summary"), result)


@pytest.mark.parametrize("caller", ["longtr", "strkit"])
@needs_tools("bcftools")
def test_1286_bed_subset_and_unconfirmed_report(tmp_path, sample, monkeypatch, caller):
    catalog = tmp_path / "loci.bed"
    loci = [
        ("FXN", 69037286, 69037304),
        ("DMPK", 69037400, 69037460),
        ("HTT_CCG", 69037600, 69037660),
        ("ATXN2", 69037800, 69037860),
    ]
    if caller == "longtr":
        catalog.write_text(
            "".join(
                f"chr9\t{start + 1}\t{end}\tGAA\t{name}\n" for name, start, end in loci
            ),
            encoding="utf-8",
        )
        script = _longtr_fixture_script()
    else:
        catalog.write_text(
            "".join(
                f"chr9\t{start}\t{end}\tMOTIF=GAA;ID={name}\n"
                for name, start, end in loci
            ),
            encoding="utf-8",
        )
        script = """
calls = []
for row in pathlib.Path(opt("--loci")).read_text().splitlines():
    chrom, start, end, fields = row.split("\\t")
    name = fields.split("ID=")[1]
    call = [9] if name == "FXN" else [9, 60]
    counts = [27] if name == "FXN" else [27, 1]
    calls.append({"locus_id": name, "contig": chrom, "start": int(start), "end": int(end),
                  "motif": "GAA", "call": call, "peaks": {"n_reads": counts}, "reads": [0]*28})
pathlib.Path(opt("--json")).write_text(json.dumps({"results": calls}))
pathlib.Path(opt("--vcf")).write_text("##fileformat=VCFv4.2\\n")
"""
    fake_tools(
        monkeypatch, tmp_path, {"LongTR" if caller == "longtr" else caller: script}
    )
    out = tmp_path / "results"
    opts = [
        "health", "repeats", *sample, "-o", str(out), "--catalog", str(catalog),
        "--caller", caller, "--loci", "HTT_CCG,FXN",
    ]  # fmt: skip
    main(opts)
    result = _manifest(out)
    tsv = _output(result, "repeat_summary")
    if caller == "strkit":
        native = json.loads(
            _output(result, "strkit_report").read_text(encoding="utf-8")
        )
        assert [row["locus_id"] for row in native["results"]] == ["FXN", "HTT_CCG"]
    else:
        import gzip

        with gzip.open(
            _output(result, "repeat_calls"), "rt", encoding="utf-8"
        ) as stream:
            assert [
                row.split("\t")[2] for row in stream if not row.startswith("#")
            ] == [
                "FXN",
                "HTT_CCG",
            ]
    fxn, flank = result["details"]["repeat_calls"]
    assert fxn["allele_1"] == 9 and fxn["allele_1_reads"] == 27
    assert fxn["confidence"] == "low"
    assert flank["allele_2"] == 60 and flank["allele_2_reads"] == 1
    assert fxn["allele_2"] == (None if caller == "strkit" else 60)
    assert fxn["status"].startswith("unresolved" if caller == "strkit" else "normal")

    report_dir = tmp_path / "report"
    main(["report", "make", "-i", sample[1], "--outdir", str(report_dir)])
    report = json.loads(
        (report_dir / "s_personal_report.json").read_text(encoding="utf-8")
    )
    section = report["sections"]["repeat_expansions"]
    assert section["status"] == "ok"
    assert "0 flagged, 1 unconfirmed, 0 normal" in section["summary"]
    [finding] = section["findings"]
    assert finding["label"] == "FXN (unconfirmed)" and finding["confidence"] == "low"
    assert "28x" in finding["detail"]
    assert "not diagnosis" in finding["disclaimer"].lower()
    assert "Repeat Expansions" in (report_dir / "s_personal_report.md").read_text(
        encoding="utf-8"
    )
    assert "Repeat Expansions" in (report_dir / "s_personal_report.html").read_text(
        encoding="utf-8"
    )

    pytest.importorskip("pyarrow")
    main([*opts, "--format", "parquet"])
    manifest = _manifest(out)
    _assert_parity(tsv, _output(manifest, "repeat_summary"), manifest)


def test_1286_clipped_custom_flank_does_not_add_a_disease_flag(
    tmp_path, sample, monkeypatch
):
    fake_tools(
        monkeypatch,
        tmp_path,
        {
            "strkit": """
pathlib.Path(opt("--json")).write_text('{"results":[]}')
pathlib.Path(opt("--vcf")).write_text("##fileformat=VCFv4.2\\n")
"""
        },
    )
    clipped = bam(
        tmp_path / "clips.bam",
        [
            f"clip{i}\t0\tchr4\t3074934\t60\t100S100M\t*\t0\t0\t{SEQ * 2}\t{'I' * 200}"
            for i in range(3)
        ],
        contigs={**HG38, "chr4": 190_214_555},
    )
    catalog = tmp_path / "clips.bed"
    catalog.write_text(
        "chr4\t3074876\t3074933\tID=HTT;MOTIF=CAG\n"
        "chr4\t3074939\t3074966\tID=HTT_CCG;MOTIF=CCG\n",
        encoding="utf-8",
    )
    out = tmp_path / "results"
    main([
        "health", "repeats", sample[0], clipped, *sample[2:],
        "--caller", "strkit", "--catalog", str(catalog), "--outdir", str(out),
    ])  # fmt: skip
    result = _manifest(out)
    assert result["metrics"]["flagged_repeats"] == 1
    assert {(w["code"], w["details"]["locus"]) for w in result["warnings"]} == {
        ("repeat_outside_normal_range", "HTT"),
        ("repeat_clipped_reads", "HTT_CCG"),
    }
    assert {
        row["locus"]: row["clipped_reads"] for row in result["details"]["repeat_calls"]
    } == {"HTT": 3, "HTT_CCG": 3}
