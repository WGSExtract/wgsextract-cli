"""``call all``: several variant types in one run, optionally merged."""

import gzip
import json
import os
import random
import shutil
import subprocess
import sys
import threading
from argparse import Namespace
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    needs_htslib,
    sam_to_bam,
    snp_sample,
    write_fasta,
)
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index as bgzip_index,
)
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index_text,
    install_cached_build_parser,
    read_vcf_gt,
    read_vcf_rows,
)
from tests.vcf_pipeline_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests.vcf_pipeline_helpers import (
    run_cli_in_process as run_cli,
)
from wgsextract_cli.commands.vcf.merge import merge_vcfs
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_SAMTOOLS_LOCK = threading.Lock()


def _session_cache_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        base = base.parent
    root = base / "vcf-call-session"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _resolve_cacheable_samtools() -> Path | None:
    configured = get_tool_path("samtools")
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_samtools(exe: str, expected: Path | None, env: Any = None) -> bool:
    if expected is None:
        return False
    if env is not None and not os.path.isabs(exe):
        return False
    try:
        candidate = shutil.which(exe) if os.sep not in exe and "/" not in exe else exe
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _run_pysam_samtools_query(
    cmd: list[str], expected_samtools: Path | None, env: Any = None
) -> tuple[int, str, str] | None:
    if (
        _pysam is None
        or len(cmd) < 3
        or not _matches_samtools(cmd[0], expected_samtools, env)
    ):
        return None
    args = cmd[1:]
    # samtools view -H [-T <ref>] <path>
    if args[0] == "view" and args[1] == "-H":
        ref: str | None = None
        if len(args) == 3:
            target = args[2]
        elif len(args) == 5 and args[2] == "-T":
            ref, target = args[3], args[4]
        else:
            return None
        if target == "-" or not Path(target).is_file():
            return None
        mode = "rc" if target.lower().endswith(".cram") else "rb"
        with _SAMTOOLS_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                kwargs: dict[str, Any] = {"check_sq": False}
                if ref is not None and mode == "rc":
                    kwargs["reference_filename"] = ref
                with _pysam.AlignmentFile(target, mode, **kwargs) as af:
                    return (0, str(af.header), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    # samtools idxstats [-@ <threads>] <bam>
    if args[0] == "idxstats" and (
        len(args) == 2 or (len(args) == 4 and args[1] == "-@")
    ):
        target = args[-1]
        if (
            target == "-"
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
            or not (
                Path(f"{target}.bai").is_file()
                or Path(target).with_suffix(".bai").is_file()
            )
        ):
            return None
        with _SAMTOOLS_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.AlignmentFile(target, "rb") as af:
                    lines = [
                        f"{s.contig}\t{af.get_reference_length(s.contig)}\t{s.mapped}\t{s.unmapped}\n"
                        for s in af.get_index_statistics()
                    ]
                    lines.append(f"*\t0\t0\t{af.nocoordinate}\n")
                return (0, "".join(lines), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    return None


_READONLY_SUFFIXES = frozenset(
    {".bam", ".bai", ".cram", ".crai", ".fa", ".fai", ".dict"}
)


def _materialize_sample_dir(src_dir: Path, dst_dir: Path) -> Path:
    """Create a private writable sample workspace sharing read-only data via hardlinks."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in src_dir.iterdir():
        if item.name in ("complete", "meta.json") or item.name.endswith(
            (".lock", ".guard")
        ):
            continue
        target = dst_dir / item.name
        if item.is_dir():
            _materialize_sample_dir(item, target)
            continue
        if item.suffix.lower() in _READONLY_SUFFIXES:
            try:
                os.link(item, target)
                continue
            except OSError:
                pass
        shutil.copy2(item, target)
    return dst_dir


@pytest.fixture(autouse=True)
def _fast_vcf_call_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if not isinstance(proc, _CompletedProcess)
            and isinstance(getattr(proc, "pid", None), int)
            and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    install_fast_htslib_queries(monkeypatch)
    install_cached_build_parser(monkeypatch)

    if _pysam is None:
        return
    expected_samtools = _resolve_cacheable_samtools()
    if expected_samtools is None:
        return
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        if same_cwd and stdin in (None, subprocess.DEVNULL):
            result = _run_pysam_samtools_query(
                cmd_list, expected_samtools, kwargs.get("env")
            )
            if result is not None:
                code, stdout_text, stderr_text = result
                text = bool(kwargs.get("text") or kwargs.get("encoding"))
                stdout_target = kwargs.get("stdout")
                stderr_target = kwargs.get("stderr")
                if stderr_target == subprocess.STDOUT:
                    stdout_text += stderr_text
                    stderr_text = ""
                    stderr_target = None
                out_stream, out_data = _deliver_stream(
                    stdout_target, stdout_text, text=text, fallback_stream=None
                )
                err_stream, err_data = _deliver_stream(
                    stderr_target, stderr_text, text=text, fallback_stream=None
                )
                return _CompletedProcess(
                    cmd_list,
                    code,
                    out_stream,
                    err_stream,
                    stdout_data=out_data,
                    stderr_data=err_data,
                )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


_HEADER = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr1,length=1000>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    "{info}"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
)


def _vcf(path: Path, sample: str, records: list[str], info: str = "") -> str:
    text = _HEADER.format(sample=sample, info=info) + "".join(records)
    return fast_bgzip_index_text(Path(f"{path}.gz"), text)


def _query(vcf: str, fmt: str) -> list[str]:
    if fmt == "%CHROM\n":
        return [row[0] for row in read_vcf_rows(vcf)]
    if fmt == "%POS\t%ALT[\t%GT]\n":
        return [
            "\t".join(
                [row[1], row[4], *(read_vcf_gt(row, i) for i in range(len(row) - 9))]
            )
            for row in read_vcf_rows(vcf)
        ]
    if fmt == "[%SAMPLE]\n":
        with gzip.open(vcf, "rt", encoding="utf-8") as stream:
            samples: list[str] = []
            count = 0
            for line in stream:
                if line.startswith("#CHROM\t"):
                    samples = line.rstrip("\r\n").split("\t")[9:]
                elif line and not line.startswith("#"):
                    count += 1
        return [sample for _ in range(count) for sample in samples]
    out = run_command(
        [get_tool_path("bcftools"), "query", "-f", fmt, vcf], capture_output=True
    )
    return out.stdout.splitlines()


@needs_htslib
@pytest.mark.parametrize(
    ("sample", "other"), [("HG002", "Sniffles"), (r"Sample \ name", "Other name ")]
)
def test_1865_merge_keeps_records_under_the_first_sample_even_with_spaces(
    tmp_path: Path, sample: str, other: str
) -> None:
    # Sniffles names its sample after the file, so an SV VCF's sample can
    # differ from the bcftools calls'; the merge must still be one sample.
    snps = _vcf(
        tmp_path / "snps.vcf",
        sample,
        ["chr1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
         "chr1\t500\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n"],
    )  # fmt: skip
    sv = _vcf(
        tmp_path / "sv.vcf",
        other,
        ["chr1\t300\t.\tN\t<DEL>\t40\tPASS\tSVTYPE=DEL;END=400\tGT\t0/1\n"],
        info='##INFO=<ID=SVTYPE,Number=1,Type=String,Description="SV type">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n',
    )
    merged = str(tmp_path / "variants.vcf.gz")

    merge_vcfs([snps, sv], merged)

    assert _query(merged, "%POS\t%ALT[\t%GT]\n") == [
        "100\tG\t0/1",
        "300\t<DEL>\t0/1",
        "500\tT\t1/1",
    ]
    samples = run_command(
        [get_tool_path("bcftools"), "query", "-l", merged], capture_output=True
    )
    assert samples.stdout.splitlines() == [sample]
    assert Path(merged + ".tbi").exists()


def test_unknown_type_is_a_usage_error():
    rc, _stdout, stderr = run_cli(
        ["call", "all", "--input", "x.bam", "--types", "snp,snv"]
    )
    assert rc == 2
    assert "not snv" in stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Delly is refused on Windows")
def test_windows_refuses_sv_as_a_usage_error():
    rc, _stdout, stderr = run_cli(
        ["call", "all", "--input", "x.bam", "--types", "snp,sv"]
    )
    assert rc == 2
    assert "delly is not supported on Windows" in stderr


@pytest.fixture(scope="module")
def _small_sample_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    work = _session_cache_root(tmp_path_factory) / "small-sample"
    complete = work / "complete"
    if not complete.is_file():
        with build_lock(str(work) + ".lock"):
            if not complete.is_file():
                staging = work.with_name(f".{work.name}.staging")
                shutil.rmtree(staging, ignore_errors=True)
                shutil.rmtree(work, ignore_errors=True)
                staging.mkdir(parents=True)
                rng = random.Random(7)
                refs = {
                    chrom: "".join(rng.choices("ACGT", k=500))
                    for chrom in ("chr1", "chr2")
                }
                write_fasta(staging / "ref.fa", refs)
                reads = [
                    *(f"@SQ\tSN:{chrom}\tLN:500" for chrom in refs),
                    "@RG\tID:s\tSM:sample",
                ]
                for chrom, ref in refs.items():
                    alt = ref[100].translate(str.maketrans("ACGT", "CGTA"))
                    for i, start in enumerate(range(50, 90)):
                        left = 150 - start
                        seq = list(ref[start : start + 140])
                        seq[100 - start] = alt
                        seq[left:left] = "GTA"
                        reads.append(
                            f"{chrom}_{i}\t{16 if i % 2 else 0}\t{chrom}\t{start + 1}\t60\t"
                            f"{left}M3I{140 - left}M\t*\t0\t0\t{''.join(seq)}\t"
                            f"{'I' * len(seq)}\tRG:Z:s"
                        )
                sam_to_bam(reads, staging / "sample.bam")
                (staging / "complete").write_text("ok\n", encoding="utf-8")
                os.replace(staging, work)
    return work


@pytest.fixture
def small_sample(tmp_path: Path, _small_sample_template: Path) -> tuple[str, Path]:
    private = _materialize_sample_dir(_small_sample_template, tmp_path / "_small_input")
    return str(private / "sample.bam"), private / "ref.fa"


def _call(
    tmp_path: Path,
    sample: tuple[str, str | Path],
    *extra: str,
    threads: int = 2,
) -> tuple[list[str], dict[str, Any]]:
    bam, fasta = sample
    rc, stdout, stderr = run_cli(
        [
            "call", "all",
            "--input", bam,
            "--ref", str(fasta),
            "--outdir", str(tmp_path),
            "--types", "snp,indel",
            "--ploidy", "2",
            "--threads", str(threads),
            "--json",
            *extra,
        ]
    )  # fmt: skip
    assert rc == 0, stderr
    document = json.loads(stdout)
    return [o["role"] for o in document["outputs"]], document


def _vcfs(folder):
    return sorted(p.name for p in folder.glob("*.vcf.gz"))


class _SharedPlainRecordsCache:
    """Session-shared cache of plain VCF records across xdist workers."""

    def __init__(self, root: Path) -> None:
        self._root = root / "plain-records"
        self._root.mkdir(parents=True, exist_ok=True)
        self._local: dict[tuple[str, ...], list[list[str]]] = {}

    def _entry_path(self, key: tuple[str, ...]) -> Path:
        slug = "_".join(part.lstrip("-") for part in key) or "default"
        return self._root / f"{slug}.json"

    def get(self, key: tuple[str, ...]) -> list[list[str]] | None:
        if key in self._local:
            return self._local[key]
        path = self._entry_path(key)
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            self._local[key] = data
            return data
        return None

    def __contains__(self, key: tuple[str, ...]) -> bool:
        return self.get(key) is not None

    def __getitem__(self, key: tuple[str, ...]) -> list[list[str]]:
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def __setitem__(self, key: tuple[str, ...], value: list[list[str]]) -> None:
        self._local[key] = value
        path = self._entry_path(key)
        if path.is_file():
            return
        with build_lock(str(path) + ".lock"):
            if not path.is_file():
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(value), encoding="utf-8")
                os.replace(tmp, path)


@pytest.fixture(scope="module")
def _plain_records_cache(
    tmp_path_factory: pytest.TempPathFactory,
) -> _SharedPlainRecordsCache:
    return _SharedPlainRecordsCache(_session_cache_root(tmp_path_factory))


def _read_vcf_records(path: Path) -> list[list[str]]:
    with gzip.open(path, "rt", encoding="utf-8") as vcf:
        return [line.split("\t") for line in vcf if not line.startswith("#")]


@needs_htslib
def test_merge_leaves_only_the_merged_vcf(tmp_path, small_sample, _plain_records_cache):
    roles, document = _call(tmp_path, small_sample, "--merge")
    assert roles == ["merged_variants"]
    assert _vcfs(tmp_path) == ["sample_snp.indel.vcf.gz"]
    assert (tmp_path / "sample_snp.indel.vcf.gz.tbi").exists()
    assert document["outputs"][0]["metrics"]["variants"] > 0
    assert set(_query(str(tmp_path / "sample_snp.indel.vcf.gz"), "%CHROM\n")) == {
        "chr1",
        "chr2",
    }
    _plain_records_cache[("--merge",)] = _read_vcf_records(
        tmp_path / "sample_snp.indel.vcf.gz"
    )


@needs_htslib
def test_gvcf_replaces_the_snp_and_indel_vcfs(
    tmp_path, small_sample, _plain_records_cache
):
    roles, _document = _call(tmp_path, small_sample, "--reference-evidence", "gvcf")
    assert roles == ["reference_evidence", "reference_evidence_index"]
    assert _vcfs(tmp_path) == ["sample_snp.indel.g.vcf.gz"]
    assert set(_query(str(tmp_path / "sample_snp.indel.g.vcf.gz"), "%CHROM\n")) == {
        "chr1",
        "chr2",
    }
    _plain_records_cache[("--reference-evidence", "gvcf")] = _read_vcf_records(
        tmp_path / "sample_snp.indel.g.vcf.gz"
    )


def _male_cram(root: Path, name: str | None) -> Namespace:
    read_group = "@RG\tID:rg" if name is None else f"@RG\tID:rg\tSM:{name}"
    sample = snp_sample(root / "sample folder", read_group, contig="chrX")
    run_wgsextract(
        "library", "facts", "set", "--input", sample.cram, "--sex", "Male",
        "--platform", "illumina",
    )  # fmt: skip
    return sample


@pytest.fixture(scope="module")
def _male_cram_templates(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str | None, tuple[Path, list[tuple[str, ...]]]]:
    cache_dir = _session_cache_root(tmp_path_factory) / "male-crams"
    cache_dir.mkdir(parents=True, exist_ok=True)
    templates: dict[str | None, tuple[Path, list[tuple[str, ...]]]] = {}
    for slug, name in (("none", None), ("spaced", "Sample name")):
        slot = cache_dir / slug
        meta = slot / "meta.json"
        if not meta.is_file():
            with build_lock(str(slot) + ".lock"):
                if not meta.is_file():
                    shutil.rmtree(slot, ignore_errors=True)
                    slot.mkdir(parents=True)
                    built = _male_cram(slot, name)
                    tmp_meta = slot / ".meta.json.tmp"
                    tmp_meta.write_text(
                        json.dumps({"calls": [list(c) for c in built.calls]}),
                        encoding="utf-8",
                    )
                    os.replace(tmp_meta, meta)
        calls = [
            tuple(c) for c in json.loads(meta.read_text(encoding="utf-8"))["calls"]
        ]
        templates[name] = (slot / "sample folder", calls)
    return templates


def _private_male_cram(
    templates: dict[str | None, tuple[Path, list[tuple[str, ...]]]],
    name: str | None,
    dest_root: Path,
) -> Namespace:
    template_folder, calls = templates[name]
    folder = _materialize_sample_dir(template_folder, dest_root / "sample folder")
    return Namespace(
        ref=str(folder / "ref.fa"),
        bam=str(folder / "s.bam"),
        cram=str(folder / "s.cram"),
        calls=calls,
    )


@needs_htslib
@pytest.mark.parametrize("name", [None, "Sample name"])
def test_1865_gvcf_preserves_spaced_cram_sample_and_male_ploidy(
    tmp_path: Path,
    _male_cram_templates: dict[str | None, tuple[Path, list[tuple[str, ...]]]],
    name: str | None,
) -> None:
    sample = _private_male_cram(_male_cram_templates, name, tmp_path)
    out = tmp_path / "gvcf output"

    roles, document = _call(
        out, (sample.cram, sample.ref),
        "--ploidy", "GRCh38", "--merge",
        "--reference-evidence=none", "--reference-evidence=gvcf",
        threads=1,
    )  # fmt: skip

    assert roles == ["merged_variants"]
    vcf = Path(document["outputs"][0]["path"])
    assert vcf.with_suffix(".gz.tbi").is_file()
    assert document["metrics"]["effective_sex"] == "Male"
    assert set(_query(str(vcf), "[%SAMPLE]\n")) == {name or sample.cram}
    calls = _query(str(vcf), "%POS\t%ALT[\t%GT]\n")
    assert f"1000\t{sample.calls[0][3]}\t1" in calls


@needs_htslib
def test_1865_gvcf_keeps_custom_ploidy_intervals_for_spaced_sample(
    tmp_path: Path,
    _male_cram_templates: dict[str | None, tuple[Path, list[tuple[str, ...]]]],
) -> None:
    sample = _private_male_cram(_male_cram_templates, "Sample name", tmp_path)
    table = tmp_path / "custom ploidy.txt"
    table.write_text("chrX 1 1300 M 1\nchrX 1 3000 F 1\n* * * * 2\n", encoding="utf-8")
    out = tmp_path / "gvcf output"

    run_wgsextract(
        "call", "small", "--input", sample.cram, "--ref", sample.ref, "--outdir", str(out),
        "--ploidy-file", str(table), "--reference-evidence=gvcf", "--threads", "1",
    )  # fmt: skip

    calls = _query(str(out / "s_snp.indel.g.vcf.gz"), "%POS\t%ALT[\t%GT]\n")
    assert f"1000\t{sample.calls[0][3]}\t1" in calls
    assert f"1550\t{sample.calls[1][3]}\t1/1" in calls


@needs_htslib
@pytest.mark.parametrize(
    ("flags", "filename"),
    [
        (["--merge"], "sample_snp.indel.vcf.gz"),
        (["--reference-evidence", "gvcf"], "sample_snp.indel.g.vcf.gz"),
    ],
)
def test_1630_and_1654_soft_masked_calls_keep_the_same_records(
    tmp_path, small_sample, _plain_records_cache, flags, filename
):
    bam, fasta = small_sample
    sequences = {
        name: seq[:90] + seq[90:170].lower() + seq[170:]
        for entry in fasta.read_text(encoding="utf-8").split(">")[1:]
        for name, seq in [entry.splitlines()]
    }
    masked = write_fasta(tmp_path / "masked.fa", sequences)

    key = tuple(flags)
    if key not in _plain_records_cache:
        _call(tmp_path / "plain", small_sample, *flags)
        _plain_records_cache[key] = _read_vcf_records(tmp_path / "plain" / filename)
    _call(tmp_path / "masked", (bam, masked), *flags)

    original = _plain_records_cache[key]
    assert any(
        len(alt) == len(fields[3]) + 3 and not alt.startswith("<")
        for fields in original
        for alt in fields[4].split(",")
    )
    assert _read_vcf_records(tmp_path / "masked" / filename) == original


@needs_htslib
def test_the_run_counts_every_type_it_called(tmp_path, small_sample):
    # PR 1060 review: each step overwrote the run's count with its own.
    _roles, document = _call(tmp_path, small_sample, threads=1)
    per_type = {o["role"]: o["metrics"]["variants"] for o in document["outputs"]}
    assert per_type["snps"] > 0 and per_type["indels"] > 0
    assert document["metrics"]["variants"] == per_type["snps"] + per_type["indels"]


@needs_htslib
def test_merge_with_one_type_still_writes_the_merged_vcf(tmp_path, small_sample):
    # PR 1060 review: one part used to skip --merge silently.
    roles, _document = _call(
        tmp_path, small_sample, "--merge", "--types", "snp", threads=1
    )
    assert roles == ["merged_variants"]
    assert _vcfs(tmp_path) == ["sample_snp.vcf.gz"]


_SV_INFO = (
    '##INFO=<ID=SVTYPE,Number=1,Type=String,Description="SV type">\n'
    '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
)


def _two_callers(folder: Path) -> tuple[str, str]:
    """A caller's SNPs and another's SV call for one sample, which the SV
    caller (like Sniffles) names after its file."""
    snps = _vcf(
        folder / "snps.vcf",
        "HG002",
        ["chr1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
         "chr1\t500\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n"],
    )  # fmt: skip
    sv = _vcf(
        folder / "sv.vcf",
        "sv",
        ["chr1\t300\t.\tN\t<DEL>\t40\tPASS\tSVTYPE=DEL;END=400\tGT\t0/1\n"],
        info=_SV_INFO,
    )
    return snps, sv


@needs_htslib
def test_vcf_merge_joins_callers_vcfs_under_the_first_sample(tmp_path):
    snps, sv = _two_callers(tmp_path)
    rc, stdout, stderr = run_cli(
        ["vcf", "merge", "--vcf-input", snps, "--extra-vcf", sv, "--json"]
    )
    assert rc == 0, stderr
    document = json.loads(stdout)
    output = next(o for o in document["outputs"] if o["role"] == "merged_variants")
    assert Path(output["path"]).name == "snps_merged.vcf.gz"
    assert _query(output["path"], "%POS\t%ALT[\t%GT]\n") == [
        "100\tG\t0/1",
        "300\t<DEL>\t0/1",
        "500\tT\t1/1",
    ]
    assert output["metrics"]["records"] == 3
    assert [w["code"] for w in document["warnings"]] == ["merge_sample_renamed"]
    # The inputs are left as they were.
    assert _query(sv, "[%SAMPLE]\n") == ["sv"]


@needs_htslib
@pytest.mark.parametrize(
    ("contig", "length", "message"),
    [
        ("chr1", 2000, "different reference builds"),
        # PR 1868 review: a build that spells chr1 as 1 is still compared.
        ("1", 2000, "different reference builds"),
        ("1", 1000, "reference's contig names"),
    ],
)
def test_vcf_merge_refuses_vcfs_called_on_different_builds(
    tmp_path, contig, length, message
):
    snps, _ = _two_callers(tmp_path)
    other = tmp_path / "other.vcf"
    other.write_text(
        _HEADER.replace("chr1,length=1000", f"{contig},length={length}").format(
            sample="HG002", info=""
        )
        + f"{contig}\t700\t.\tG\tA\t50\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    rc, _, stderr = run_cli(
        ["vcf", "merge", "--vcf-input", snps, "--extra-vcf", bgzip_index(other)]
    )
    assert rc == 2
    assert message in stderr
    assert not list(tmp_path.rglob("*_merged.vcf.gz"))


@needs_htslib
def test_vcf_merge_refuses_an_output_that_is_an_extra_input(tmp_path):
    # PR 1868 review: a hard link names the extra VCF another way.
    snps, sv = _two_callers(tmp_path)
    alias = tmp_path / "alias.vcf.gz"
    alias.hardlink_to(sv)
    before = Path(sv).read_bytes()
    rc, _, stderr = run_cli(
        ["vcf", "merge", "--vcf-input", snps, "--extra-vcf", sv]
        + ["--output", str(alias)]
    )
    assert rc != 0
    assert "would overwrite an input" in stderr
    assert Path(sv).read_bytes() == before


def test_vcf_call_names_an_sv_only_merge_after_its_caller():
    # PR 1868 review: each caller's merge in one folder keeps its own file.
    from wgsextract_cli.commands.call.all import _merged_name

    assert (
        _merged_name("sample.bam", ["snp", "indel"], False, ["delly"])
        == "sample_snp.indel.vcf.gz"
    )
    assert (
        _merged_name("sample.bam", ["snp", "indel", "cnv"], True, ["delly"])
        == "sample_snp.indel.cnv.g.vcf.gz"
    )
    assert _merged_name("sample.bam", ["sv"], False, ["delly"]) == "sample_sv.vcf.gz"
    assert (
        _merged_name("sample.bam", ["sv"], False, ["sniffles"])
        == "sample_sv.sniffles.vcf.gz"
    )


def test_vcf_merge_needs_a_second_vcf(tmp_path):
    lone = tmp_path / "lone.vcf.gz"
    lone.write_bytes(b"")
    rc, _, stderr = run_cli(["vcf", "merge", "--vcf-input", str(lone)])
    assert rc == 2
    assert "at least two VCFs" in stderr


@needs_htslib
def test_2787_call_small_bcftools_dry_run_plans_without_writing(tmp_path):
    from wgsextract_cli import api

    sample = snp_sample(tmp_path / "sample", "@RG\tID:rg\tSM:S1")
    out_dir = tmp_path / "dry_out"
    result = api.call.small(
        api.CallSmallParams(
            input=Path(sample.bam),
            ref=Path(sample.ref),
            outdir=out_dir,
            dry_run=True,
        )
    )
    assert result.exit_code == 0
    assert result.details["dry_run"] is True
    assert result.details["caller"] == "bcftools"
    assert set(result.details["tools"]) == {"bcftools", "tabix"}
    assert any(path.endswith(".vcf.gz") for path in result.details["outputs"])
    assert not any(Path(path).exists() for path in result.details["outputs"])
    assert not list(out_dir.glob("*.vcf*"))
