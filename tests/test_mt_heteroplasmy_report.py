"""#1175: mtDNA heteroplasmy levels, confidence and reviewed variants in `report`.

Real mutserve (haplocheck's) calls reads on the real rCRS; hand-written
mutserve outputs cover what such reads can't easily show (references,
conflicts, missing files)."""

from __future__ import annotations

import base64
import csv
import functools
import gzip
import hashlib
import json
import os
import platform
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.haplogrep_helpers import mini_tree as mini_tree
from tests.htslib_helpers import needs_htslib, needs_tools, sam_to_bam, write_fasta
from tests.network_helpers import blocked_network as blocked_network
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import cached_tool_version
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.commands import lineage as lineage_cmd
from wgsextract_cli.commands._lineage import heteroplasmy
from wgsextract_cli.core import dependency_checks, operation_signals
from wgsextract_cli.core import personal_report as pr
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.ref_library.mitochondrial import pinned_sequences
from wgsextract_cli.core.results import CommandResult, collecting

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

RCRS = pinned_sequences()[0]
MT = "lineage mt"
_REPO_ROOT = Path(__file__).resolve().parents[1]
_TOOL_VERSION_MEM: dict[str, str] = {}


def _make_mt_disk_tool_version(cache_dir: Path):
    def _mt_disk_tool_version(tool: str, *, full_banner: bool = False) -> str | None:
        if reason := (
            dependency_checks.unsupported_windows_arm64_tool(tool)
            or dependency_checks.tool_unsupported_reason(tool)
        ):
            return f"Error: {reason}"
        cmd_base = dependency_checks.get_tool_path(tool)
        if not cmd_base or not cacheable_tool(cmd_base):
            return cached_tool_version(tool, full_banner=full_banner)
        try:
            dependency_checks.assert_native_windows_command([cmd_base])
        except (OSError, ValueError) as error:
            return f"Error: {error}"
        resolved = Path(cmd_base).resolve()
        exe_stamp = file_stamp(resolved)
        lock_path = _REPO_ROOT / "pixi.lock"
        key = hashlib.sha256(
            json.dumps(
                [
                    tool,
                    str(resolved),
                    exe_stamp,
                    _raw_file_sha256(str(resolved), exe_stamp),
                    _raw_file_sha256(str(lock_path), file_stamp(lock_path)),
                    dependency_checks.sys.platform,
                    platform.machine(),
                ],
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        version = _TOOL_VERSION_MEM.get(key)
        if version is None:
            cache_file = cache_dir / f"{key}.txt"
            if cache_file.is_file():
                with open(cache_file, encoding="utf-8") as stream:
                    version = stream.read()
                _TOOL_VERSION_MEM[key] = version
        if version is not None:
            operation_signals.checkpoint()
            return version if full_banner else version.partition("\n")[0]
        version = cached_tool_version(tool, full_banner=True)
        if version is None or version.startswith("Error:"):
            return version
        _TOOL_VERSION_MEM[key] = version
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp_file = cache_dir / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp_file, "w", encoding="utf-8") as stream:
                stream.write(version)
            os.replace(tmp_file, cache_dir / f"{key}.txt")
        except OSError:
            tmp_file.unlink(missing_ok=True)
        return version if full_banner else version.partition("\n")[0]

    return _mt_disk_tool_version


@pytest.fixture(scope="module")
def _mt_session_tool_version_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return shared_basetemp_cache(tmp_path_factory, "mt-tool-versions")


@pytest.fixture(scope="module")
def _mt_session_java_cache_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return shared_basetemp_cache(tmp_path_factory, "mt-heteroplasmy-java")


@pytest.fixture(autouse=True)
def _fast_htslib(
    monkeypatch: pytest.MonkeyPatch,
    reuse_tool_versions: None,
    _mt_session_tool_version_dir: Path,
) -> None:
    del reuse_tool_versions
    install_fast_htslib_queries(monkeypatch)
    monkeypatch.setattr(
        dependency_checks,
        "get_tool_version",
        _make_mt_disk_tool_version(_mt_session_tool_version_dir),
    )


@functools.cache
def _raw_file_sha256(path_str: str, stamp: object = None) -> str:
    del stamp
    with open(path_str, "rb") as stream:
        return hashlib.sha256(stream.read()).hexdigest()


def _clear_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _encode_stream(value: Any) -> dict[str, Any]:
    if value is None:
        return {"kind": "none", "data": None}
    if isinstance(value, bytes):
        return {"kind": "bytes", "data": base64.b64encode(value).decode("ascii")}
    return {"kind": "str", "data": str(value)}


def _decode_stream(payload: dict[str, Any]) -> Any:
    kind = payload["kind"]
    if kind == "none":
        return None
    if kind == "bytes":
        return base64.b64decode(payload["data"].encode("ascii"))
    return str(payload["data"])


def _disk_cache_digest(exe: Path, jar: Path, key: tuple[Any, ...]) -> str:
    payload = json.dumps(
        {
            "v": 1,
            "pixi_lock": _raw_file_sha256(str(_REPO_ROOT / "pixi.lock")),
            "test_file": _raw_file_sha256(str(Path(__file__).resolve())),
            "exe_sha256": _raw_file_sha256(str(exe)),
            "jar_sha256": _raw_file_sha256(str(jar)),
            "key": key,
        },
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _read_disk_java_entry(
    entry_dir: Path,
) -> tuple[int, Any, Any, dict[str, bytes], bytes | None] | None:
    if not (entry_dir / "complete").is_file():
        return None
    meta_path = entry_dir / "meta.json"
    if not meta_path.is_file():
        return None
    with open(meta_path, encoding="utf-8") as stream:
        meta = json.load(stream)
    cwd_files: dict[str, bytes] = {}
    cwd_root = entry_dir / "cwd"
    for rel_name in meta["cwd_files"]:
        file_path = cwd_root / rel_name
        if not file_path.is_file():
            return None
        with open(file_path, "rb") as stream:
            cwd_files[rel_name] = stream.read()
    abs_out_bytes: bytes | None = None
    if meta["has_abs_out"]:
        abs_path = entry_dir / "abs_out.bin"
        if not abs_path.is_file():
            return None
        with open(abs_path, "rb") as stream:
            abs_out_bytes = stream.read()
    return (
        int(meta["returncode"]),
        _decode_stream(meta["stdout"]),
        _decode_stream(meta["stderr"]),
        cwd_files,
        abs_out_bytes,
    )


def _write_disk_java_entry(
    entry_dir: Path,
    entry: tuple[int, Any, Any, dict[str, bytes], bytes | None],
) -> None:
    rc, stdout, stderr, cwd_files, abs_out_bytes = entry
    staging = entry_dir.with_name(f"{entry_dir.name}.staging.{os.getpid()}")
    _clear_path(entry_dir)
    _clear_path(staging)
    staging.mkdir(parents=True)
    try:
        if cwd_files:
            cwd_root = staging / "cwd"
            cwd_root.mkdir()
            for rel_name, payload in cwd_files.items():
                with open(cwd_root / rel_name, "wb") as stream:
                    stream.write(payload)
        if abs_out_bytes is not None:
            with open(staging / "abs_out.bin", "wb") as stream:
                stream.write(abs_out_bytes)
        meta = {
            "returncode": rc,
            "stdout": _encode_stream(stdout),
            "stderr": _encode_stream(stderr),
            "cwd_files": sorted(cwd_files),
            "has_abs_out": abs_out_bytes is not None,
        }
        with open(staging / "meta.json", "w", encoding="utf-8") as stream:
            json.dump(meta, stream)
        with open(staging / "complete", "wb") as stream:
            stream.write(b"")
        staging.rename(entry_dir)
    except BaseException:
        _clear_path(staging)
        raise


def _reads(pos: int, n: int, alt: str | None = None, *, both: bool = True) -> list[str]:
    """``n`` 50 bp reads over rCRS ``pos`` (1-based), carrying ``alt`` there if
    given, on alternating strands (forward only unless ``both``)."""
    start = pos - 26
    seq = RCRS[start : start + 50]
    if alt:
        seq = seq[:25] + alt + seq[26:]
    tag = f"{pos}{alt or 'ref'}{'' if both else 'fwd'}"
    return [
        f"{tag}_{i}\t{16 if both and i % 2 else 0}\tchrM\t{start + 1}\t60\t50M\t*\t0"
        f"\t0\t{seq}\t{'I' * 50}"
        for i in range(n)
    ]


def _sites(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["hgvs"]: s for s in report["sections"]["mitochondrial"]["sites"]}


def _file_sha256(path: Path) -> str:
    if path.name.endswith(".vcf.gz"):
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            normalized = "".join(
                line for line in stream if not line.startswith("##bcftools_")
            )
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    if path.suffix == ".bam":
        try:
            import pysam

            hasher = hashlib.sha256()
            with pysam.AlignmentFile(str(path), "rb") as bam:
                for line in str(bam.header).splitlines():
                    if not line.startswith("@PG\t"):
                        hasher.update(line.encode("utf-8"))
                for rec in bam.fetch(until_eof=True):
                    hasher.update(rec.to_string().encode("utf-8"))
            return hasher.hexdigest()
        except Exception:
            pass
    with open(path, "rb") as stream:
        return hashlib.sha256(stream.read()).hexdigest()


def _extract_jar_pair(cmd: list[str]) -> tuple[Path, Path, list[str]] | None:
    import shutil

    if "-jar" not in cmd:
        return None
    jar_idx = cmd.index("-jar")
    if jar_idx + 1 >= len(cmd):
        return None
    exe = shutil.which(cmd[0]) or cmd[0]
    exe_path, jar_path = Path(exe), Path(cmd[jar_idx + 1])
    if not (exe_path.is_file() and jar_path.is_file()):
        return None
    return exe_path.resolve(), jar_path.resolve(), cmd[jar_idx + 2 :]


def _resolved_mt_jars() -> set[tuple[Path, Path]]:
    """Exact (resolved java executable, resolved jar) pairs for installed mt tools."""
    from wgsextract_cli.core.dependencies import get_tool_path

    pairs: set[tuple[Path, Path]] = set()
    hg_tool = get_tool_path("haplogrep3")
    hc_tool = get_tool_path("haplocheck")
    if not (hg_tool and hc_tool):
        return pairs
    hg_cmd = lineage_cmd._jar_command(hg_tool, "haplogrep3.jar")
    hc_cmd = lineage_cmd._jar_command(hc_tool, "haplocheck.jar")
    ms_cmd = lineage_cmd._mutserve_command(hc_cmd)
    for cmd in (hg_cmd, hc_cmd, ms_cmd):
        extracted = _extract_jar_pair(cmd)
        if extracted is not None:
            pairs.add((extracted[0], extracted[1]))
    return pairs


def _match_mt_java_call(
    cmd: list[str], known_jars: set[tuple[Path, Path]]
) -> tuple[Path, Path, list[str]] | None:
    extracted = _extract_jar_pair(cmd)
    if extracted is None or (extracted[0], extracted[1]) not in known_jars:
        return None
    return extracted


def _haplogrep_config_key(cwd: Path | None) -> Any:
    """Fingerprint ``cwd/haplogrep3.yaml`` and all tree files it references."""
    if cwd is None:
        return None
    config_path = cwd / "haplogrep3.yaml"
    if not config_path.is_file():
        return ("haplogrep3.yaml", None)
    with open(config_path, "rb") as stream:
        raw = stream.read()
    try:
        parsed = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        return ("haplogrep3.yaml:raw", hashlib.sha256(raw).hexdigest())
    if not isinstance(parsed, dict):
        return ("haplogrep3.yaml:raw", hashlib.sha256(raw).hexdigest())
    normalized: dict[str, Any] = {}
    for k, v in parsed.items():
        if k == "phylotrees" and isinstance(v, list):
            tree_entries: list[Any] = []
            for item in v:
                if isinstance(item, str):
                    target = Path(item)
                    if not target.is_absolute():
                        target = cwd / target
                    if target.is_file():
                        tree_dir = target.parent
                        files = [
                            (
                                p.relative_to(tree_dir).as_posix(),
                                _file_sha256(p),
                            )
                            for p in sorted(tree_dir.rglob("*"))
                            if p.is_file()
                        ]
                        tree_entries.append(("file", target.name, files))
                    elif target.is_dir():
                        files = [
                            (
                                p.relative_to(target).as_posix(),
                                _file_sha256(p),
                            )
                            for p in sorted(target.rglob("*"))
                            if p.is_file()
                        ]
                        tree_entries.append(("dir", files))
                    else:
                        tree_entries.append(("missing", item))
                else:
                    tree_entries.append(("other", item))
            normalized[k] = tree_entries
        else:
            normalized[k] = v
    return (
        "haplogrep3.yaml:parsed",
        hashlib.sha256(
            json.dumps(normalized, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest(),
    )


def _java_call_key(
    exe: Path, jar: Path, args: list[str], cwd: Path | None
) -> tuple[Any, ...]:
    """Key a deterministic mt Java call on resolved binaries, args, config/trees,
    and input digests."""
    key_parts: list[Any] = [str(exe), str(jar), _haplogrep_config_key(cwd)]
    skip_next = False
    for idx, tok in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if tok == "--out" and idx + 1 < len(args):
            key_parts.append(("--out", Path(args[idx + 1]).name))
            skip_next = True
            continue
        if tok == "--in" and idx + 1 < len(args):
            in_path = Path(args[idx + 1])
            key_parts.append(
                ("--in", _file_sha256(in_path) if in_path.is_file() else args[idx + 1])
            )
            skip_next = True
            continue
        if tok == "--threads" and idx + 1 < len(args):
            skip_next = True
            continue
        candidate = (cwd / tok) if (cwd and not Path(tok).is_absolute()) else Path(tok)
        if tok and not tok.startswith("-") and candidate.is_file():
            key_parts.append((Path(tok).name, _file_sha256(candidate)))
        else:
            key_parts.append(tok)
    return tuple(key_parts)


@pytest.fixture(scope="module")
def _mt_sample_inputs(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("mt-heteroplasmy-inputs")
    ref = write_fasta(root / "ref.fa", {"chrM": RCRS})
    reads = [
        *_reads(1555, 140),
        *_reads(1555, 60, "G"),  # MT-RNR1 risk allele at 30%
        *_reads(3243, 120, "G"),  # homoplasmic
        *_reads(11778, 180),
        *_reads(11778, 20, "A", both=False),  # forward strand only
        *_reads(8344, 150),  # covered, no ALT
        *_reads(1494, 20),  # covered, too few reads to rule out
    ]
    bam = Path(sam_to_bam(["@SQ\tSN:chrM\tLN:16569", *reads], root / "kit.bam"))
    return ref, bam


@pytest.fixture(scope="module")
def _mt_java_cache() -> dict[
    tuple[Any, ...], tuple[int, Any, Any, dict[str, bytes], bytes | None]
]:
    return {}


@needs_htslib
@needs_tools("haplogrep3", "java", "haplocheck")
@pytest.mark.parametrize("raw_state", ["normal", "missing_raw", "empty_raw"])
def test_1175_report_keeps_mutserve_levels_at_reviewed_variants(
    tmp_path,
    mini_tree,
    blocked_network,
    monkeypatch,
    _mt_sample_inputs,
    _mt_java_cache,
    _mt_session_java_cache_dir,
    raw_state,
):
    folder = tmp_path / "kit"
    folder.mkdir()
    ref, bam = _mt_sample_inputs
    known_jars = _resolved_mt_jars()
    real_run_command = lineage_cmd.run_command

    def cached_run_command(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if not (isinstance(cmd, list) and known_jars):
            return real_run_command(cmd, *args, **kwargs)
        matched = _match_mt_java_call([str(x) for x in cmd], known_jars)
        if matched is None:
            return real_run_command(cmd, *args, **kwargs)
        exe, jar, rest = matched
        cwd_arg = kwargs.get("cwd")
        cwd_path = Path(cwd_arg) if cwd_arg else None
        out_path: Path | None = None
        if "--out" in rest:
            out_tok = rest[rest.index("--out") + 1]
            candidate = Path(out_tok)
            if candidate.is_absolute():
                out_path = candidate

        def _replay(
            cached: tuple[int, Any, Any, dict[str, bytes], bytes | None],
        ) -> subprocess.CompletedProcess[Any]:
            rc, stdout, stderr, cwd_files, abs_out_bytes = cached
            if cwd_path is not None:
                for rel_name, payload in cwd_files.items():
                    with open(cwd_path / rel_name, "wb") as stream:
                        stream.write(payload)
            if out_path is not None and abs_out_bytes is not None:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with open(out_path, "wb") as stream:
                    stream.write(abs_out_bytes)
            return subprocess.CompletedProcess(cmd, rc, stdout, stderr)

        def _execute_and_capture() -> tuple[
            subprocess.CompletedProcess[Any],
            tuple[int, Any, Any, dict[str, bytes], bytes | None],
        ]:
            before: dict[str, tuple[int, int]] = {}
            if cwd_path is not None and cwd_path.is_dir():
                before = {
                    p.name: (p.stat().st_size, p.stat().st_mtime_ns)
                    for p in cwd_path.iterdir()
                    if p.is_file()
                }
            completed = real_run_command(cmd, *args, **kwargs)
            cwd_files: dict[str, bytes] = {}
            if cwd_path is not None and cwd_path.is_dir():
                for p in cwd_path.iterdir():
                    if not p.is_file():
                        continue
                    stamp = (p.stat().st_size, p.stat().st_mtime_ns)
                    if before.get(p.name) != stamp:
                        with open(p, "rb") as stream:
                            cwd_files[p.name] = stream.read()
            abs_out_bytes = None
            if out_path is not None and out_path.is_file():
                with open(out_path, "rb") as stream:
                    abs_out_bytes = stream.read()
            captured = (
                completed.returncode,
                completed.stdout,
                completed.stderr,
                cwd_files,
                abs_out_bytes,
            )
            return completed, captured

        key = _java_call_key(exe, jar, rest, cwd_path)
        entry = _mt_java_cache.get(key)
        if entry is not None:
            return _replay(entry)

        if cacheable_tool(str(exe)) and cacheable_tool(str(jar)):
            digest = _disk_cache_digest(exe, jar, key)
            entry_dir = _mt_session_java_cache_dir / digest
            disk_entry = _read_disk_java_entry(entry_dir)
            if disk_entry is not None:
                _mt_java_cache[key] = disk_entry
                return _replay(disk_entry)
            _mt_session_java_cache_dir.mkdir(parents=True, exist_ok=True)
            with build_lock(str(entry_dir) + ".lock"):
                disk_entry = _read_disk_java_entry(entry_dir)
                if disk_entry is not None:
                    _mt_java_cache[key] = disk_entry
                    return _replay(disk_entry)
                completed, captured = _execute_and_capture()
                _write_disk_java_entry(entry_dir, captured)
                _mt_java_cache[key] = captured
                return completed

        completed, captured = _execute_and_capture()
        _mt_java_cache[key] = captured
        return completed

    monkeypatch.setattr(lineage_cmd, "run_command", cached_run_command)

    if raw_state != "normal":
        original_open = Path.open
        empty_table = tmp_path / "empty.txt"
        empty_table.touch()

        def without_raw_table(path, *args, **kwargs):
            if path.name == "heteroplasmies_raw.txt":
                if raw_state == "missing_raw":
                    raise FileNotFoundError(path)
                return original_open(empty_table, *args, **kwargs)
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", without_raw_table)

    result = api.lineage.mt(
        api.LineageMtParams(input=bam, ref=ref, outdir=folder, contamination=True)
    )
    kept = {o.role: Path(o.path).name for o in result.outputs}
    if raw_state != "normal":
        # An unusable raw table must not turn a completed lineage run into a failure.
        assert {"haplogroup_report", "heteroplasmy_calls"} <= kept.keys()
        assert "heteroplasmy_site_evidence" not in kept
        assert "mt_median_depth" not in result.metrics
        assert result.metrics["mt_heteroplasmies"] >= 1
        assert {w.code for w in result.warnings} >= {"mt_evidence_missing"}
        report = pr.build_report(folder)
        section = report["sections"]["mitochondrial"]
        assert {w["code"] for w in section["warnings"]} >= {"mt_evidence_missing"}
        assert _sites(report)["m.1555A>G"]["state"] == "not_assessed"
        return
    assert {"heteroplasmy_calls", "heteroplasmy_site_evidence"} <= kept.keys()
    # The haplogroup report still names the run's manifest.
    assert (
        folder / "manifests" / f"{kept['haplogroup_report']}.manifest.json"
    ).is_file()
    assert result.details["heteroplasmy"]["mt_reference"]["origin"] == "rCRS"
    assert result.metrics["mt_heteroplasmies"] >= 1

    report = pr.build_report(folder)
    section = report["sections"]["mitochondrial"]
    assert section["status"] == "ok"
    sites = _sites(report)
    risk, disease = sites["m.1555A>G"], sites["m.3243A>G"]
    # The supported 30% fraction survives; it isn't rounded to 0/1 or 1.
    assert (risk["state"], risk["confidence"]) == ("heteroplasmic", "high")
    assert risk["level"] == pytest.approx(0.3, abs=0.02)
    assert (disease["state"], disease["level"]) == ("homoplasmic", 1.0)
    weak = sites["m.11778G>A"]
    assert (weak["state"], weak["confidence"]) == ("weak_evidence", "low")
    assert "strand_bias" in weak["reasons"] and weak["level_rev"] == 0
    assert sites["m.8344A>G"]["state"] == "not_detected"
    low = sites["m.1494C>T"]
    assert (low["state"], low["reasons"]) == ("not_assessed", ["mt_low_depth"])
    assert sites["m.3460G>A"]["reasons"] == ["mt_no_coverage"]

    findings = {f["label"]: f for f in section["findings"]}
    mtrnr1 = findings["MT-RNR1 m.1555A>G"]
    assert "aminoglycoside" in mtrnr1["value"]
    variant = mtrnr1["variant"]
    assert (variant["genotype"], variant["zygosity"]) == (None, "heteroplasmic")
    assert (variant["chrom"], mtrnr1["evidence"]["region"]) == ("rCRS", "chrM:1555")
    assert mtrnr1["evidence"]["file"] == kept["heteroplasmy_calls"]
    assert (
        findings["MT-ND4 m.11778G>A"]["evidence"]["file"]
        == kept["heteroplasmy_site_evidence"]
    )
    assert variant["clinical_evidence"]["id"] == risk["clinvar_id"] == "9628"
    assert section["resource"]["clinvar_release"] == "2026-11-15"
    assert "PMID 34032273" in section["resource"]["cpic_citation"]
    assert set(findings) == {
        "MT-RNR1 m.1555A>G",
        "MT-TL1 m.3243A>G",
        "MT-ND4 m.11778G>A",
    }

    written = api.report.make(api.ReportMakeParams(workspace=folder))
    files = {o.role: Path(o.path) for o in written.outputs}
    page = files["report_html"].read_text(encoding="utf-8")
    assert "30.0%" in page and "not a prescribing instruction" in page
    assert "ClinVar release 2026-11-15" in files["report_markdown"].read_text(
        encoding="utf-8"
    )
    with files["findings_table"].open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    row = next(r for r in rows if r["label"] == "MT-RNR1 m.1555A>G")
    assert (row["section"], row["zygosity"], row["genotype"]) == (
        "mitochondrial",
        "heteroplasmic",
        "",
    )
    assert float(row["alt_fraction"]) == pytest.approx(0.3, abs=0.02)


# --- hand-written mutserve outputs --------------------------------------------

_RAW_HEADER = (
    "SAMPLE\tPOS\tREF\tTOP-FWD\tMINOR-FWD\tTOP-REV\tMINOR-REV\tCOV-FWD\tCOV-REV\t"
    "COV-TOTAL\tTYPE\tLEVEL\t%A\t%C\t%G\t%T\t%D\t%N\t%a\t%c\t%g\t%t\t%d\t%n\n"
)


def _raw_row(pos: int, ref: str, fwd: int, rev: int, alt: str, level: float) -> str:
    fractions = [
        str(level if b == alt else (1 - level) if b == ref else 0.0) for b in "ACGTDN"
    ]
    return (
        "\t".join(
            ["s", str(pos), ref, ref, alt, ref, alt, str(fwd), str(rev), str(fwd + rev)]
            + ["0", "0.0", *fractions, *fractions]
        )
        + "\n"
    )


def _mutserve_run(
    folder: Path,
    *,
    origin: str | None = "rCRS",
    calls: tuple[str, ...] = (),
    raw: tuple[str, ...] = (),
    contamination: str = "NO",
    keep_raw: bool = True,
) -> None:
    """A `lineage mt --contamination` run's manifest and files."""
    (folder / "manifests").mkdir(parents=True, exist_ok=True)
    cram = folder / "kit.cram"
    cram.write_text("x", encoding="utf-8")
    vcf = folder / "mutserve_heteroplasmies.vcf.gz"
    with gzip.open(vcf, "wt", encoding="utf-8") as stream:
        stream.write(
            "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\t"
            "FORMAT\tsample.bam\n" + "".join(calls)
        )
    table = folder / "mutserve_heteroplasmies.raw.txt.gz"
    if keep_raw:
        with gzip.open(table, "wt", encoding="utf-8") as stream:
            stream.write(_RAW_HEADER + "".join(raw))
    document = {
        "schema": "wgsextract.result/1",
        "command": MT,
        "status": "ok",
        "inputs": [{"path": str(cram), "role": "input"}],
        "outputs": [
            {"path": str(vcf), "role": "heteroplasmy_calls"},
            {"path": str(table), "role": "heteroplasmy_site_evidence"},
        ],
        "metrics": {"haplogroup": "H", "mt_contamination": contamination},
        "warnings": [],
        "details": {
            "heteroplasmy": {
                "caller": "mutserve",
                "version": "2.0.0-rc12",
                "mt_reference": {"origin": origin, "contig": "chrM"},
            }
        },
        "manifest": str(folder / "manifests" / "haplogrep_results.txt.manifest.json"),
        "provenance": {"finished": "2026-01-01T00:00:00+00:00"},
    }
    (folder / "manifests" / "haplogrep_results.txt.manifest.json").write_text(
        json.dumps(document), encoding="utf-8"
    )


def _call(pos: int, ref: str, alt: str, gt: str, level: float, depth: int) -> str:
    return f"chrM\t{pos}\t.\t{ref}\t{alt}\t.\tPASS\t.\tGT:AF:DP\t{gt}:{level}:{depth}\n"


@pytest.mark.parametrize(
    ("input_name", "contamination", "has_evidence", "status"),
    [
        ("kit.cram", False, False, "not_run"),
        ("kit.vcf.gz", True, False, "not_run"),
        ("kit.cram", True, False, "failed"),
        ("kit.cram", False, True, "ok"),
    ],
)
def test_1175_only_failed_heteroplasmy_attempts_affect_the_section(
    tmp_path, input_name, contamination, has_evidence, status
):
    if has_evidence:
        _mutserve_run(tmp_path)
    sample = tmp_path / input_name
    sample.touch()
    failed = tmp_path / "manifests" / "failed.manifest.json"
    failed.parent.mkdir(exist_ok=True)
    failed.write_text(
        json.dumps(
            {
                "schema": "wgsextract.result/1",
                "command": MT,
                "status": "failed",
                "inputs": [{"path": str(sample), "role": "input"}],
                "outputs": [
                    {
                        "path": str(tmp_path / "missing.vcf.gz"),
                        "role": "heteroplasmy_calls",
                    },
                ],
                "error": {"message": "haplogroup analysis failed"},
                "provenance": {
                    "finished": "2026-01-02T00:00:00+00:00",
                    "params": {"contamination": contamination},
                },
                "manifest": str(failed),
            }
        ),
        encoding="utf-8",
    )
    report = pr.build_report(tmp_path, results=[failed])
    section = report["sections"]["mitochondrial"]
    assert section["status"] == status
    if status == "failed":
        assert section["sources"][0]["manifest"] == "manifests/failed.manifest.json"
    elif has_evidence:
        assert section["sources"][0]["latest_attempt"] is None


def test_1175_an_unconfirmed_mt_reference_assesses_nothing(tmp_path):
    folder = tmp_path / "kit"
    _mutserve_run(
        folder,
        origin=None,
        calls=(_call(1555, "A", "G", "1", 1.0, 900),),
        raw=(_raw_row(1555, "A", 450, 450, "G", 1.0),),
    )
    section = pr.build_report(folder)["sections"]["mitochondrial"]
    assert {s["state"] for s in section["sites"]} == {"not_assessed"}
    assert {w["code"] for w in section["warnings"]} == {"mt_reference_unconfirmed"}
    assert section["findings"] == []


@pytest.mark.parametrize(
    ("raw", "calls", "state", "reasons"),
    [
        # 40 reads support a 30% call, but can't make it high confidence.
        ((_raw_row(1555, "A", 20, 20, "G", 0.3),), (_call(1555, "A", "G", "0/1", 0.3, 40),),
         "heteroplasmic", ["mt_low_depth"]),
        # Below 10%, a call is weak evidence, not a negative.
        ((_raw_row(1555, "A", 500, 500, "G", 0.04),), (_call(1555, "A", "G", "0/1", 0.04, 1000),),
         "weak_evidence", ["mt_below_supported_level"]),
        # The read table's base disagrees with the reviewed variant's REF.
        ((_raw_row(1555, "C", 500, 500, "G", 0.3),), (), "not_assessed", ["mt_reference_conflict"]),
        # PR review: a 100% call over reads with 30% ALT is a conflict, not a homoplasmy.
        ((_raw_row(1555, "A", 500, 500, "G", 0.3),), (_call(1555, "A", "G", "1", 1.0, 1000),),
         "not_assessed", ["mt_evidence_conflict"]),
        # A call without reads behind it.
        ((), (_call(1555, "A", "G", "1", 1.0, 900),), "not_assessed", ["mt_evidence_conflict"]),
        # No ALT at 60 reads doesn't rule out a 10% heteroplasmy.
        ((_raw_row(1555, "A", 30, 30, "G", 0.0),), (), "not_assessed", ["mt_low_depth"]),
        ((_raw_row(1555, "A", 60, 60, "G", 0.0),), (), "not_detected", []),
    ],
)  # fmt: skip
def test_1175_low_depth_and_conflicting_evidence_are_not_negatives(
    tmp_path, raw, calls, state, reasons
):
    folder = tmp_path / "kit"
    _mutserve_run(folder, calls=calls, raw=raw)
    site = _sites(pr.build_report(folder))["m.1555A>G"]
    assert (site["state"], site["reasons"]) == (state, reasons)


def test_1630_lowercase_alts_at_one_site_keep_their_own_levels(tmp_path):
    """PR review: mutserve gives one AF per allele, in GT order (2/1: ALT 2
    first); both m.8993 variants are heteroplasmic, not conflicts."""
    folder = tmp_path / "kit"
    fractions = {"C": "0.3", "G": "0.7"}
    raw = "\t".join(
        ["s", "8993", "T", "G", "C", "G", "C", "500", "500", "1000", "0", "0.0"]
        + [fractions.get(b, "0.0") for b in "ACGTDN"] * 2
    )
    call = "chrM\t8993\t.\tt\tc,g\t.\tPASS\t.\tGT:AF:DP\t2/1:0.7,0.3:1000\n"
    _mutserve_run(folder, calls=(call,), raw=(raw + "\n",))
    sites = _sites(pr.build_report(folder))
    levels = [
        (sites[v]["state"], sites[v]["level"]) for v in ("m.8993T>G", "m.8993T>C")
    ]
    assert levels == [("heteroplasmic", 0.7), ("heteroplasmic", 0.3)]


def test_1175_nonfinite_vcf_numbers_fall_back_to_the_read_table(tmp_path):
    _mutserve_run(
        tmp_path,
        calls=("chrM\t1555\t.\tA\tG\t.\tPASS\t.\tGT:AF:DP\t0/1:NaN:Infinity\n",),
        raw=(_raw_row(1555, "A", 500, 500, "G", 0.3),),
    )
    report = pr.build_report(tmp_path)
    site = _sites(report)["m.1555A>G"]
    assert (site["state"], site["level"], site["depth"]) == ("heteroplasmic", 0.3, 1000)
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize("depth", ["10.9", "-1"])
def test_1175_invalid_vcf_depth_does_not_override_valid_read_depth(tmp_path, depth):
    _mutserve_run(
        tmp_path,
        calls=(f"chrM\t1555\t.\tA\tG\t.\tPASS\t.\tGT:AF:DP\t0/1:0.3:{depth}\n",),
        raw=(_raw_row(1555, "A", 500, 500, "G", 0.3),),
    )
    site = _sites(pr.build_report(tmp_path))["m.1555A>G"]
    assert (site["state"], site["level"], site["depth"]) == ("heteroplasmic", 0.3, 1000)


@pytest.mark.parametrize("gt", ["./1", "1|."])
def test_partial_mutserve_genotype_is_unassessed_and_uncounted(tmp_path, gt):
    from wgsextract_cli.core import mt_heteroplasmy as mt

    _mutserve_run(
        tmp_path,
        calls=(_call(1555, "A", "G", gt, 0.99, 100),),
        raw=(_raw_row(1555, "A", 50, 50, "G", 0.99),),
    )
    site = _sites(pr.build_report(tmp_path))["m.1555A>G"]
    assert site["state"] == "not_assessed"
    calls = mt.read_calls(tmp_path / "mutserve_heteroplasmies.vcf.gz")
    assert mt.count_calls(calls) == {"homoplasmies": 0, "heteroplasmies": 0}


def test_1175_alt_not_in_genotype_remains_uncalled(tmp_path):
    _mutserve_run(
        tmp_path,
        calls=("chrM\t1555\t.\tA\tC,G\t.\tPASS\t.\tGT:AF:DP\t0/1:0.7:1000\n",),
        raw=(_raw_row(1555, "A", 500, 500, "G", 0.3),),
    )
    site = _sites(pr.build_report(tmp_path))["m.1555A>G"]
    assert (site["state"], site["reasons"]) == ("weak_evidence", ["mt_not_called"])


@pytest.mark.parametrize(
    ("alts", "genotype", "af"),
    [("G", "1", "1.01"), ("C,G", "2/1", "1.01,0")],
)
def test_1175_out_of_range_vcf_af_cannot_be_reported_as_101_percent(
    tmp_path, alts, genotype, af
):
    _mutserve_run(
        tmp_path,
        calls=(
            f"chrM\t1555\t.\tA\t{alts}\t.\tPASS\t.\tGT:AF:DP\t{genotype}:{af}:1000\n",
        ),
        raw=(_raw_row(1555, "A", 500, 500, "G", 1.0),),
    )
    site = _sites(pr.build_report(tmp_path))["m.1555A>G"]
    assert (site["state"], site["level"]) == ("homoplasmic", 1.0)


def test_1175_uncalled_weak_signal_links_to_the_read_table(tmp_path):
    _mutserve_run(tmp_path, raw=(_raw_row(1555, "A", 500, 500, "G", 0.03),))
    (finding,) = pr.build_report(tmp_path)["sections"]["mitochondrial"]["findings"]
    assert "mt_not_called" in finding["confidence_reasons"]
    assert finding["evidence"]["file"] == "mutserve_heteroplasmies.raw.txt.gz"


def test_1175_an_unreadable_base_fraction_is_not_a_negative(tmp_path):
    """PR review: an unreadable %G on a covered strand made 1,000 reads look
    like a supported negative; the evidence is unreadable instead."""
    folder = tmp_path / "kit"
    row = _raw_row(1555, "A", 500, 500, "G", 0.0).split("\t")
    row[14] = "x"  # %G
    _mutserve_run(folder, raw=("\t".join(row),))
    section = pr.build_report(folder)["sections"]["mitochondrial"]
    assert "mt_evidence_missing" in {w["code"] for w in section["warnings"]}
    assert _sites({"sections": {"mitochondrial": section}})["m.1555A>G"]["state"] == (
        "not_assessed"
    )


def test_1175_an_uncovered_strand_needs_no_fractions(tmp_path):
    folder = tmp_path / "kit"
    row = _raw_row(1555, "A", 150, 0, "G", 0.0).split("\t")
    row[18:24] = ["NaN"] * 6  # the reverse strand's fractions
    _mutserve_run(folder, raw=("\t".join(row) + "\n",))
    assert _sites(pr.build_report(folder))["m.1555A>G"]["state"] == "not_detected"


def test_1175_chm13_evidence_is_read_at_rcrs_positions(tmp_path):
    folder = tmp_path / "kit"
    # m.1555 is CHM13v2.0 chrM 979.
    _mutserve_run(
        folder,
        origin="CHM13v2.0's chrM",
        calls=(_call(979, "A", "G", "0/1", 0.25, 1000),),
        raw=(_raw_row(979, "A", 500, 500, "G", 0.25),),
    )
    report = pr.build_report(folder)
    site = _sites(report)["m.1555A>G"]
    assert (site["state"], site["level"]) == ("heteroplasmic", 0.25)
    (finding,) = report["sections"]["mitochondrial"]["findings"]
    assert finding["evidence"]["region"] == "chrM:979"
    assert (finding["variant"]["chrom"], finding["variant"]["pos"]) == ("rCRS", 1555)


def test_1175_heteroplasmy_in_a_contaminated_run_is_low_confidence(tmp_path):
    folder = tmp_path / "kit"
    _mutserve_run(
        folder,
        contamination="YES",
        calls=(_call(1555, "A", "G", "0/1", 0.3, 1000),),
        raw=(_raw_row(1555, "A", 500, 500, "G", 0.3),),
    )
    (finding,) = pr.build_report(folder)["sections"]["mitochondrial"]["findings"]
    assert (finding["confidence"], finding["confidence_reasons"]) == (
        "low",
        ["mt_contamination"],
    )


def test_1175_missing_evidence_is_reported_not_read_as_negative(tmp_path):
    folder = tmp_path / "kit"
    _mutserve_run(folder, keep_raw=False)
    section = pr.build_report(folder)["sections"]["mitochondrial"]
    assert "mt_evidence_missing" in {w["code"] for w in section["warnings"]}
    assert section["counts"]["not_detected"] == 0
    assert {s["reasons"][0] for s in section["sites"]} == {"mt_evidence_missing"}


@pytest.mark.parametrize("evidence", ["empty_vcf", "corrupt_gzip"])
def test_1175_invalid_calls_file_never_produces_a_supported_negative(
    tmp_path, evidence
):
    _mutserve_run(tmp_path, raw=(_raw_row(1555, "A", 500, 500, "G", 0.0),))
    calls = tmp_path / "mutserve_heteroplasmies.vcf.gz"
    if evidence == "empty_vcf":
        calls.write_bytes(gzip.compress(b""))
    else:
        valid = bytearray(
            gzip.compress(b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n")
        )
        # Set the first DEFLATE block's type to the reserved value 3.
        valid[10] |= 0b110
        calls.write_bytes(valid)
    report = pr.build_report(tmp_path)
    section = report["sections"]["mitochondrial"]
    assert "mt_evidence_missing" in {warning["code"] for warning in section["warnings"]}
    assert _sites(report)["m.1555A>G"]["state"] == "not_assessed"


def test_2787_junction_depth_summary_detects_circular_origin_dropoff():
    from wgsextract_cli.core import mt_heteroplasmy as mt

    def _site(depth: int) -> mt.Reads:
        half = depth // 2
        return mt.Reads("A", half, depth - half, {"A": 1.0}, {"A": 1.0})

    length = 16569
    uniform = {p: _site(400) for p in range(1, length + 1)}
    uniform_summary = mt.junction_depth_summary(uniform, length)
    assert uniform_summary["junction_median_depth"] == 400.0
    assert uniform_summary["interior_median_depth"] == 400.0
    assert uniform_summary["start_median_depth"] == 400.0
    assert uniform_summary["end_median_depth"] == 400.0

    dropped = {
        p: _site(80 if p <= 300 or p > length - 300 else 400)
        for p in range(1, length + 1)
    }
    dropped_summary = mt.junction_depth_summary(dropped, length)
    assert dropped_summary["junction_median_depth"] == 80.0
    assert dropped_summary["interior_median_depth"] == 400.0
    assert dropped_summary["start_median_depth"] == 80.0
    assert dropped_summary["end_median_depth"] == 80.0


@pytest.mark.parametrize(
    ("low", "named"),
    [
        ((), None),
        (("start",), "near position 1 (median 150x"),
        (("end",), "near position 16569 (median 150x"),
        (("start", "end"), "near positions 1 (median 150x) and 16569 (median 150x)"),
    ],
)
def test_a_depth_drop_at_either_mitochondrial_end_is_reported(tmp_path, low, named):
    calls = "calls.vcf.gz"
    with gzip.open(tmp_path / calls, "wt", encoding="utf-8") as stream:
        stream.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\ts\n")

    def depth(position: int) -> int:
        side = "start" if position <= 300 else "end" if position > 16269 else None
        return 150 if side in low else 400

    (tmp_path / heteroplasmy.raw_name(calls)).write_text(
        _RAW_HEADER
        + "".join(
            _raw_row(p, "A", depth(p) // 2, depth(p) // 2, "G", 0.0)
            for p in range(1, 16570)
        ),
        encoding="utf-8",
    )
    fasta = tmp_path / "ref.fa"
    fasta.write_text(f">chrM\n{RCRS}\n", encoding="utf-8")
    outdir = tmp_path / "out"
    outdir.mkdir()
    result = CommandResult(command=MT)
    with collecting(result):
        heteroplasmy.keep(
            tmp_path,
            calls,
            outdir,
            origin="rCRS",
            contig="chrM",
            fasta=str(fasta),
            version=None,
        )

    messages = [
        warning.message
        for warning in result.warnings
        if warning.code == "mt_circular_junction_low_depth"
    ]
    assert len(messages) == (named is not None)
    assert named is None or named in messages[0]
