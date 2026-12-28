from __future__ import annotations

import base64
import copy
import csv
import gzip
import hashlib
import json
import os
import shutil
import stat
import struct
import subprocess
import threading
from collections.abc import Mapping, Sequence
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_htslib
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.api.cohort import (
    CohortExportBeaconParams,
    CohortSummarizeParams,
    export_beacon,
    summarize,
)
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.results import fingerprint

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL
_SUPPORTED_SPAWN_KWARGS = frozenset(
    {
        "stdin",
        "stdout",
        "stderr",
        "cwd",
        "env",
        "text",
        "encoding",
        "errors",
        "shell",
        "executable",
    }
)


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


class _ContextCompletedProcess(_CompletedProcess):
    """Popen-compatible shim supporting ``with popen(...) as proc:``."""

    def __enter__(self) -> _ContextCompletedProcess:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.stdout is not None and hasattr(self.stdout, "close"):
            self.stdout.close()
        if self.stderr is not None and hasattr(self.stderr, "close"):
            self.stderr.close()


def _resolve_pinned_tool(tool: str) -> Path | None:
    if os.name == "nt":
        return None
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        resolved = Path(configured).resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return None
    return resolved


def _path_entries_all_absolute(path_env: str) -> bool:
    entries = path_env.split(os.pathsep)
    if not entries:
        return False
    return all(bool(entry) and Path(entry).is_absolute() for entry in entries)


def _matches_tool(
    exe: Any, expected: Path | None, path_env: str, *, same_cwd: bool
) -> bool:
    if os.name == "nt" or expected is None or not isinstance(exe, str) or not exe:
        return False
    try:
        has_sep = os.sep in exe or "/" in exe
        if has_sep:
            path = Path(exe)
            if not same_cwd and not path.is_absolute():
                return False
        else:
            if not same_cwd and not _path_entries_all_absolute(path_env):
                return False
            candidate = shutil.which(exe, path=path_env)
            if not candidate:
                return False
            path = Path(candidate)
        resolved = path.resolve(strict=True)
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            return False
        return resolved == expected
    except OSError:
        return False


def _resolve_effective_cwd(cwd: Any) -> tuple[Path, bool] | None:
    try:
        current = Path.cwd().resolve()
    except OSError:
        return None
    if cwd is None:
        return current, True
    if not isinstance(cwd, (str, os.PathLike)):
        return None
    raw = os.fspath(cwd)
    if not isinstance(raw, str) or not raw:
        return None
    candidate = Path(raw)
    try:
        if not candidate.is_dir():
            return None
        resolved = candidate.resolve()
    except OSError:
        return None
    return resolved, (resolved == current)


def _is_bgzf_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            fixed = stream.read(12)
            if len(fixed) < 12 or fixed[:4] != b"\x1f\x8b\x08\x04":
                return False
            xlen = struct.unpack("<H", fixed[10:12])[0]
            extra = stream.read(xlen)
            if len(extra) < xlen:
                return False
    except OSError:
        return False
    pos = 0
    while pos + 4 <= len(extra):
        si1 = extra[pos]
        si2 = extra[pos + 1]
        slen = struct.unpack("<H", extra[pos + 2 : pos + 4])[0]
        pos += 4
        if pos + slen > len(extra):
            return False
        if si1 == ord("B") and si2 == ord("C") and slen == 2:
            return True
        pos += slen
    return False


def _valid_variant_magic(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            head = stream.read(4)
    except OSError:
        return False
    suffix = path.suffix.lower()
    if head[:2] == b"\x1f\x8b" or suffix in (".gz", ".bgz"):
        return _is_bgzf_file(path)
    if suffix == ".bcf":
        return head == b"BCF\x02"
    return True


def _coerce_cmd_strings(command: Sequence[Any]) -> list[str] | None:
    parts: list[str] = []
    for item in command:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, os.PathLike):
            raw = os.fspath(item)
            if not isinstance(raw, str):
                return None
            parts.append(raw)
        else:
            return None
    return parts


def _resolve_input_path(raw: str, effective_cwd: Path) -> Path | None:
    if not raw or raw.startswith("-"):
        return None
    candidate = Path(raw)
    resolved = candidate if candidate.is_absolute() else (effective_cwd / candidate)
    try:
        if not resolved.is_file():
            return None
    except OSError:
        return None
    return resolved


def _run_readonly_bcftools_query(
    pysam_mod: Any, args: list[str], effective_cwd: Path
) -> tuple[int, str, str] | None:
    samtools_error = getattr(pysam_mod, "SamtoolsError", OSError)
    exc_types = (OSError, ValueError, KeyError, samtools_error)

    # bcftools view -h --no-version <file>  OR  bcftools view --no-version -h <file>
    # Plain `bcftools view -h <file>` without `--no-version` is always delegated.
    if (
        len(args) == 4
        and args[0] == "view"
        and (
            (args[1] == "-h" and args[2] == "--no-version")
            or (args[1] == "--no-version" and args[2] == "-h")
        )
    ):
        target = _resolve_input_path(args[3], effective_cwd)
        if target is None or not _valid_variant_magic(target):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.VariantFile(str(target)) as vf:
                    return (0, str(vf.header), "")
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # bcftools query -l <file>
    if len(args) == 3 and args[0] == "query" and args[1] == "-l":
        target = _resolve_input_path(args[2], effective_cwd)
        if target is None or not _valid_variant_magic(target):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.VariantFile(str(target)) as vf:
                    samples = list(vf.header.samples)
                out = "\n".join(samples) + "\n" if samples else ""
                return (0, out, "")
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # bcftools view -H -r <single_region> <file>
    if len(args) == 5 and args[0] == "view" and args[1] == "-H" and args[2] == "-r":
        region = args[3]
        if not region or region.startswith("-") or "," in region:
            return None
        target = _resolve_input_path(args[4], effective_cwd)
        if target is None or not _valid_variant_magic(target):
            return None
        if not (Path(f"{target}.csi").is_file() or Path(f"{target}.tbi").is_file()):
            return None
        contig = region.split(":", 1)[0]
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.VariantFile(str(target)) as vf:
                    if contig not in vf.header.contigs:
                        return None
                    out = "".join(str(rec) for rec in vf.fetch(region=region))
                return (0, out, "")
            except exc_types:
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    return None


@pytest.fixture(autouse=True)
def _fast_cohort_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    from tests._vcf_cli_helpers import install_cached_build_parser

    install_cached_build_parser(monkeypatch)
    pysam_mod = _get_pysam() if os.name != "nt" else None
    bcftools_expected = (
        _resolve_pinned_tool("bcftools") if pysam_mod is not None else None
    )
    if os.name != "nt" and pysam_mod is not None and bcftools_expected is not None:
        real_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            key: str,
            command: Sequence[str] | str,
            *,
            new_group: bool = True,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            if (
                os.name != "nt"
                and factory is None
                and not kwargs.get("shell")
                and kwargs.get("executable") is None
                and set(kwargs).issubset(_SUPPORTED_SPAWN_KWARGS)
                and not isinstance(command, str)
                and isinstance(command, Sequence)
                and len(command) >= 3
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stdout") == subprocess.PIPE
                and kwargs.get("stderr")
                in (subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT)
                and (
                    kwargs.get("encoding") is None
                    or (
                        isinstance(kwargs.get("encoding"), str)
                        and kwargs["encoding"].lower().replace("_", "-")
                        in ("utf-8", "utf8")
                    )
                )
                and (
                    kwargs.get("errors") is None
                    or (
                        isinstance(kwargs.get("errors"), str)
                        and kwargs["errors"] in ("strict", "replace", "ignore")
                    )
                )
            ):
                env = kwargs.get("env")
                if env is None:
                    path_env = os.environ.get("PATH")
                elif isinstance(env, Mapping):
                    path_env = env.get("PATH")
                else:
                    path_env = None
                cwd_info = _resolve_effective_cwd(kwargs.get("cwd"))
                if (
                    isinstance(path_env, str)
                    and cwd_info is not None
                    and _matches_tool(
                        command[0],
                        bcftools_expected,
                        path_env,
                        same_cwd=cwd_info[1],
                    )
                ):
                    cmd_list = _coerce_cmd_strings(command)
                    result = (
                        _run_readonly_bcftools_query(
                            pysam_mod, cmd_list[1:], cwd_info[0]
                        )
                        if cmd_list is not None
                        else None
                    )
                    if result is not None and cmd_list is not None:
                        code, out_text, err_text = result
                        text_mode = bool(
                            kwargs.get("text")
                            or kwargs.get("encoding")
                            or kwargs.get("errors")
                        )
                        stdout_target = kwargs.get("stdout")
                        stderr_target = kwargs.get("stderr")
                        if stderr_target == subprocess.STDOUT:
                            out_text += err_text
                            err_text = ""
                            stderr_target = None
                        out_stream, out_data = _deliver_stream(
                            stdout_target,
                            out_text,
                            text=text_mode,
                            fallback_stream=None,
                        )
                        err_stream, err_data = _deliver_stream(
                            stderr_target,
                            err_text,
                            text=text_mode,
                            fallback_stream=None,
                        )
                        return _ContextCompletedProcess(
                            cmd_list,
                            code,
                            out_stream,
                            err_stream,
                            stdout_data=out_data,
                            stderr_data=err_data,
                        )
            return real_spawn(
                self,
                key,
                command,
                new_group=new_group,
                factory=factory,
                **kwargs,
            )

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)

    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(process_registry.ProcessRegistry.spawn,),
    )


def run_cli_in_process(argv: Sequence[str]) -> tuple[int, str, str]:
    from tests.fakes.in_process_cli import run_cli_in_process as _run

    return _run(argv)


def _write_fasta_and_fai(path: Path, sequences: Mapping[str, str]) -> Path:
    fasta_chunks: list[bytes] = []
    fai_lines: list[bytes] = []
    offset = 0
    for name, seq in sequences.items():
        header = f">{name}\n".encode("ascii")
        body = f"{seq}\n".encode("ascii")
        seq_offset = offset + len(header)
        fasta_chunks.append(header)
        fasta_chunks.append(body)
        fai_lines.append(
            f"{name}\t{len(seq)}\t{seq_offset}\t{len(seq)}\t{len(seq) + 1}\n".encode(
                "ascii"
            )
        )
        offset += len(header) + len(body)
    path.write_bytes(b"".join(fasta_chunks))
    Path(f"{path}.fai").write_bytes(b"".join(fai_lines))
    return path


def _binding(path: Path) -> dict[str, str]:
    return {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _vcf(path: Path, name: str, records: str, *, scope: bool = False) -> Path:
    provenance = (
        '##wgseReferenceEvidence=<Schema="wgsextract.reference_evidence/1",'
        'Engine="deepvariant",Version="1",QualityModel="gq",Region="chr1:20-50">\n'
        if scope
        else ""
    )
    content = (
        "##fileformat=VCFv4.2\n"
        "##reference=GRCh38\n"
        "##contig=<ID=chr1,length=50>\n"
        "##DeepVariant_version=1.9\n"
        '##ALT=<ID=NON_REF,Description="Unknown alternate">\n'
        '##FILTER=<ID=LowQual,Description="Low quality">\n'
        '##FORMAT=<ID=FT,Number=1,Type=String,Description="Sample filter">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        + provenance
        + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{name}\n"
        + records
    )
    path.write_bytes(content.encode("utf-8"))
    return path


def _ensure_cohort_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, dict[str, object]]:
    from tests.vcf_pipeline_helpers import fast_bgzip_index
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_dir = shared_basetemp_cache(tmp_path_factory, "cohort-templates")
    entry = cache_dir / "cohort-template"
    ready = cache_dir / "cohort-template.ready"
    manifest_path = entry / "secret-cohort.json"
    if ready.is_file() and manifest_path.is_file():
        return entry, json.loads(manifest_path.read_text(encoding="utf-8"))
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if ready.is_file() and manifest_path.is_file():
            return entry, json.loads(manifest_path.read_text(encoding="utf-8"))
        staging = (
            cache_dir / f"cohort-template.staging.{os.getpid()}.{threading.get_ident()}"
        )
        ready.unlink(missing_ok=True)
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(entry, ignore_errors=True)
        staging.mkdir(parents=True)
        tmp_ready = (
            cache_dir
            / f".cohort-template.ready.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            ref = _write_fasta_and_fai(
                staging / "secret-reference.fa", {"chr1": "A" * 50}
            )
            manifest = staging / "secret-cohort.json"
            specs = [
                (
                    "chr1\t10\tsecret-id\tA\tC,G\t.\tPASS\t.\tGT:DP:GQ\t1|2:20:60\n"
                    "chr1\t20\t.\tAA\tCA,A\t.\tPASS\t.\tGT:DP:GQ\t0/1:20:60\n"
                    "chr1\t30\t.\tA\tG\t.\tLowQual\t.\tGT:DP:GQ\t0/1:20:50\n"
                    "chr1\t30\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t0/1:20:50\n"
                    "chr1\t40\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t1/.:20:60\n",
                    "chr1\t1\t.\tA\t<NON_REF>\t.\tPASS\tEND=9\tGT:MIN_DP:GQ\t0/0:15:50\n"
                    "chr1\t16\t.\tA\t<NON_REF>\t.\tPASS\tEND=19\tGT:MIN_DP:GQ\t0/0:15:50\n",
                ),
                (
                    "chr1\t10\t.\tA\tT\t.\tPASS\t.\tGT:DP:GQ\t1:15:50\n"
                    "chr1\t19\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t0/1:20:50\n"
                    "chr1\t20\t.\tA\tC\t.\tPASS\t.\tGT:DP:GQ:FT\t0/0:20:50:LowQual\n",
                    "chr1\t15\t.\tA\t<NON_REF>\t.\tPASS\tEND=25\tGT:MIN_DP:GQ\t0/0:12:60\n",
                ),
                (
                    "",
                    "chr1\t6\t.\tA\t<NON_REF>\t.\tPASS\tEND=15\tGT:MIN_DP:GQ\t0/0:20:60\n",
                ),
                (
                    "",
                    "chr1\t20\t.\tA\t<NON_REF>\t.\tPASS\tEND=25\tGT:MIN_DP:GQ\t0/0:20:5\n",
                ),
            ]
            rows = []
            for i, (variants, evidence) in enumerate(specs):
                name = f"secret-sample-{i}"
                vcf = _vcf(staging / f"secret-variants-{i}.vcf", name, variants)
                if i == 1:
                    vcf.write_bytes(
                        vcf.read_text(encoding="utf-8")
                        .replace("chr1", "1")
                        .encode("utf-8")
                    )
                gvcf = _vcf(
                    staging / f"secret-evidence-{i}.g.vcf",
                    name,
                    evidence,
                    scope=i == 3,
                )
                compressed = fast_bgzip_index(gvcf)
                rows.append(
                    {
                        "id": f"secret-person-{i}",
                        "sample": name,
                        "variants": _binding(vcf),
                        "evidence": _binding(Path(compressed)),
                    }
                )
            document: dict[str, object] = {
                "schema": "wgsextract.cohort/1",
                "assembly": "GRCh38",
                "caller": "deepvariant",
                "reference": _binding(ref),
                "reference_index": _binding(ref.with_suffix(".fa.fai")),
                "participants": rows,
            }
            manifest.write_bytes(json.dumps(document).encode("utf-8"))
            staging.rename(entry)
            tmp_ready.write_bytes(b"ready\n")
            tmp_ready.replace(ready)
            return entry, document
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            tmp_ready.unlink(missing_ok=True)
            raise


@pytest.fixture()
def cohort(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory):
    root, document = _ensure_cohort_template(tmp_path_factory)
    for item in root.iterdir():
        if item.is_file():
            shutil.copy2(item, tmp_path / item.name)
    return tmp_path / "secret-cohort.json", copy.deepcopy(document)


def _ensure_beacon_cohort_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    from tests.vcf_pipeline_helpers import fast_bgzip_index
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_dir = shared_basetemp_cache(tmp_path_factory, "cohort-templates")
    entry = cache_dir / "beacon-cohort-template"
    ready = cache_dir / "beacon-cohort-template.ready"
    if ready.is_file() and entry.is_dir():
        return entry
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if ready.is_file() and entry.is_dir():
            return entry
        staging = (
            cache_dir
            / f"beacon-cohort-template.staging.{os.getpid()}.{threading.get_ident()}"
        )
        ready.unlink(missing_ok=True)
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(entry, ignore_errors=True)
        staging.mkdir(parents=True)
        tmp_ready = (
            cache_dir
            / f".beacon-cohort-template.ready.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            fasta = _write_fasta_and_fai(
                staging / "secret-beacon.fa", {"chr1": "A" * 50}
            )
            samples = [f"secret-sample-{i}" for i in range(5)]
            variants = _vcf(
                staging / "secret-joint.vcf",
                "\t".join(samples),
                "chr1\t10\tsecret-variant\tA\tC,G\t.\tPASS\t.\tGT:DP:GQ\t"
                "1/2:20:60\t1/1:20:60\t0/0:20:60\t0/0:20:60\t./.:.:.\n"
                "chr1\t11\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t"
                "1/1:20:60\t1/1:20:60\t0/1:20:60\t0/0:20:60\t./.:.:.\n"
                "chr1\t12\t.\tA\tT\t.\tPASS\t.\tGT:DP:GQ\t"
                "1/1:20:60\t0/0:20:60\t0/0:20:60\t0/0:20:60\t./.:.:.\n"
                "chr1\t13\t.\tA\tT\t.\tPASS\t.\tGT:DP:GQ\t"
                "0/1:20:60\t0/1:20:60\t0/0:20:60\t./.:.:.\t./.:.:.\n"
                "chr1\t15\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t"
                "0/1:20:60\t0/1:20:60\t0/0:20:60\t0/0:20:60\t./.:.:.\n",
            )
            evidence = _vcf(
                staging / "secret-evidence.vcf",
                "\t".join(samples),
                "chr1\t1\t.\tA\t<NON_REF>\t.\tPASS\tEND=50\tGT:MIN_DP:GQ\t"
                + "\t".join(["0/0:20:60"] * len(samples))
                + "\n",
            )
            evidence = Path(fast_bgzip_index(evidence))
            manifest = staging / "secret-beacon.cohort.json"
            manifest.write_bytes(
                json.dumps(
                    {
                        "schema": "wgsextract.cohort/1",
                        "assembly": "GRCh38",
                        "caller": "deepvariant",
                        "reference": _binding(fasta),
                        "reference_index": _binding(fasta.with_suffix(".fa.fai")),
                        "participants": [
                            {
                                "id": f"secret-participant-{i}",
                                "sample": sample,
                                "variants": _binding(variants),
                                "evidence": _binding(evidence),
                            }
                            for i, sample in enumerate(samples)
                        ],
                    }
                ).encode("utf-8")
            )
            staging.rename(entry)
            tmp_ready.write_bytes(b"ready\n")
            tmp_ready.replace(ready)
            return entry
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            tmp_ready.unlink(missing_ok=True)
            raise


@pytest.fixture()
def beacon_cohort(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory):
    template_root = _ensure_beacon_cohort_template(tmp_path_factory)
    for item in template_root.iterdir():
        if item.is_file():
            shutil.copy2(item, tmp_path / item.name)
    return tmp_path / "secret-beacon.cohort.json"


@cache
def _beacon_validators() -> tuple[str, Draft202012Validator, Draft202012Validator]:
    fixtures = Path(__file__).parent / "fixtures" / "beacon"
    pinned = (
        "https://raw.githubusercontent.com/ga4gh/beacon/"
        "c6558bf2e6494df3905f7b2df66e903dfe509500/"
    )
    sources = {
        pinned + path.relative_to(fixtures).as_posix(): path
        for path in fixtures.rglob("*.json")
    }
    sources["https://w3id.org/ga4gh/schema/vrs/1.3/vrs.json"] = (
        fixtures / "vrs" / "vrs.json"
    )
    registry = Registry().with_resources(
        (url, Resource.from_contents(json.loads(path.read_text(encoding="utf-8"))))
        for url, path in sources.items()
    )
    envelope = pinned + "framework/json/responses/beaconResultsetsResponse.json"
    model = pinned + (
        "models/json/beacon-v2-default-model/genomicVariations/defaultSchema.json"
    )
    return (
        model,
        Draft202012Validator({"$ref": envelope}, registry=registry),
        Draft202012Validator({"$ref": model}, registry=registry),
    )


def _validate_beacon(document):
    model, envelope_validator, record_validator = _beacon_validators()
    assert document["meta"]["returnedSchemas"] == [
        {"entityType": "genomicVariation", "schema": model}
    ]
    envelope_validator.validate(document)
    records = document["response"]["resultSets"][0]["results"]
    for record in records:
        record_validator.validate(record)
    return records


def test_1443_beacon_exports_only_eligible_allele_aggregates(beacon_cohort, tmp_path):
    dest = tmp_path / "beacon"
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + 'network_mode = "off"\ncohort_min_samples = 4\n'
        "cohort_min_allele_count = 2\ncohort_min_carriers = 2\n",
        encoding="utf-8",
    )
    returncode, stdout, stderr = run_cli_in_process(
        [
            "--config",
            str(config),
            "cohort",
            "export-beacon",
            str(beacon_cohort),
            "--outdir",
            str(dest),
            "--json",
        ]
    )
    assert returncode == 0, stderr
    result = json.loads(stdout)
    output = dest / "cohort.beacon.json"
    raw = output.read_text(encoding="utf-8")
    records = _validate_beacon(json.loads(raw))
    assert [
        (
            variant["variation"]["location"]["interval"]["start"]["value"],
            variant["variation"]["alternateBases"],
            variant["info"],
            variant["frequencyInPopulations"][0]["frequencies"][0]["alleleFrequency"],
        )
        for variant in records
    ] == [
        (9, "C", {"referenceName": "chr1", "alleleCount": 3, "alleleNumber": 8}, 3 / 8),
        (
            14,
            "G",
            {"referenceName": "chr1", "alleleCount": 2, "alleleNumber": 8},
            2 / 8,
        ),
    ]
    digest = base64.urlsafe_b64encode(hashlib.sha512(b"A" * 50).digest()[:24]).decode()
    assert records[0]["variation"]["location"]["sequence_id"] == f"ga4gh:SQ.{digest}"
    assert result["metrics"]["rows"] == len(records)
    recorded = Path(result["manifest"]).read_text(encoding="utf-8")
    assert "secret-" not in raw + stdout + stderr + recorded
    assert "caseLevelData" not in raw and "genotype" not in raw
    assert list(dest.glob("cohort.*.json")) == [output]
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) & 0o077 == 0


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({}, "cohort size"),
        (
            {
                "min_samples": 4,
                "min_allele_count": 2,
                "min_carriers": 2,
                "region": "chr1:11-13",
            },
            "no variants",
        ),
    ],
)
def test_1443_beacon_refuses_when_no_aggregate_can_be_released(
    beacon_cohort, tmp_path, options, reason
):
    dest = tmp_path / "refused"
    result = export_beacon(
        CohortExportBeaconParams(cohort_manifest=beacon_cohort, outdir=dest, **options),
        check=False,
    )
    assert result.error is not None
    assert reason in result.error.message
    assert not list(dest.glob("*beacon*.json"))
    assert not list(dest.glob("*.partial*"))


def test_1288_cohort_counts_reference_missing_other_alt_and_partial(cohort, tmp_path):
    manifest, _ = cohort
    dest = tmp_path / "result"
    log = tmp_path / "run.log"
    returncode, stdout, stderr = run_cli_in_process(
        [
            "cohort",
            "summarize",
            str(manifest),
            "--outdir",
            str(dest),
            "--log-file",
            str(log),
            "--json",
        ]
    )
    assert returncode == 0, stderr
    table = dest / "cohort.variants.tsv"
    with table.open(encoding="utf-8", newline="") as stream:
        rows = {
            (row["pos"], row["alt"]): row
            for row in csv.DictReader(stream, delimiter="\t")
        }
    assert list(rows) == [
        ("10", "C"),
        ("10", "G"),
        ("10", "T"),
        ("19", "G"),
        ("20", "C"),
        ("30", "G"),
        ("40", "G"),
    ]
    for alt in ("C", "G", "T"):
        row = rows["10", alt]
        assert (row["ac"], row["an"], float(row["af"])) == ("1", "5", 0.2)
        assert (
            row["callable_samples"],
            row["reference_called_samples"],
            row["not_assessed_samples"],
        ) == ("3", "1", "1")
        assert (row["n_het"], row["n_hemi"]) == (
            ("0", "1") if alt == "T" else ("1", "0")
        )
    assert rows["20", "C"]["an"] == "2"
    assert rows["19", "G"]["an"] == "4"
    assert rows["19", "G"]["reference_called_samples"] == "1"
    assert rows["20", "C"]["uncallable_samples"] == "2"
    assert rows["20", "C"]["not_assessed_samples"] == "1"
    assert rows["30", "G"]["an"] == "0"
    assert rows["30", "G"]["af"] == ""
    assert rows["40", "G"]["ac"] == "0"
    result = json.loads(stdout)
    assert result["metrics"]["rows"] == len(rows)
    assert result["metrics"]["samples"] == 4
    assert any(
        warning["code"] == "cohort_sensitive_summary" for warning in result["warnings"]
    )
    assert all(row["below_disclosure_threshold"] == "true" for row in rows.values())
    assert not (dest / "cohort.variants.export.tsv").exists()
    recorded = Path(result["manifest"]).read_text(encoding="utf-8")
    assert "secret-" not in stdout + stderr + recorded + table.read_text(
        encoding="utf-8"
    )
    assert "secret-" not in log.read_text(encoding="utf-8") + log.with_suffix(
        ".log.provenance.json"
    ).read_text(encoding="utf-8")
    assert not (dest / "cohort.participants.private.json").exists()


def test_1442_small_cells_are_flagged_locally_and_omitted_from_exports(
    cohort, tmp_path
):
    manifest, document = cohort
    # A homozygote has two ALT copies but is still only one carrier.
    person = document["participants"][0]
    variants = tmp_path / person["variants"]["path"]
    with variants.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write("chr1\t11\t.\tA\tT\t.\tPASS\t.\tGT:DP:GQ\t1/1:20:60\n")
    person["variants"] = _binding(variants)
    manifest.write_text(json.dumps(document), encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + "cohort_min_samples = 2\ncohort_min_allele_count = 2\ncohort_min_carriers = 2\n",
        encoding="utf-8",
    )

    def run(dest, *options, use_config=False):
        returncode, stdout, stderr = run_cli_in_process(
            [
                "cohort",
                "summarize",
                str(manifest),
                "--outdir",
                str(dest),
                "--export",
                "--json",
                *(["--config", str(config)] if use_config else []),
                *options,
            ]
        )
        assert returncode == 0, stderr
        return json.loads(stdout)

    def read_table(path):
        with path.open(encoding="utf-8", newline="") as stream:
            return list(csv.DictReader(stream, delimiter="\t"))

    dest = tmp_path / "default"
    result = run(dest)
    assert read_table(dest / "cohort.variants.export.tsv") == []
    assert "cohort_small_cohort" in {w["code"] for w in result["warnings"]}

    dest = tmp_path / "configured"
    result = run(dest, use_config=True)
    assert read_table(dest / "cohort.variants.export.tsv") == []
    assert "cohort_small_cohort" not in {w["code"] for w in result["warnings"]}
    assert any(
        row["pos"] == "11"
        and row["ac"] == "2"
        and row["below_disclosure_threshold"] == "true"
        for row in read_table(dest / "cohort.variants.tsv")
    )

    dest = tmp_path / "override"
    result = run(dest, "--min-carriers", "1", use_config=True)
    assert read_table(dest / "cohort.variants.export.tsv") == [
        {
            "chrom": "chr1",
            "pos": "11",
            "ref": "A",
            "alt": "T",
            "carriers": "1",
        }
    ]
    if os.name == "posix":
        assert (
            stat.S_IMODE((dest / "cohort.variants.export.tsv").stat().st_mode) & 0o077
            == 0
        )
    warnings = {w["code"]: w for w in result["warnings"]}
    assert warnings["cohort_low_allele_count"]["details"]["minimum"] == 2
    assert "cohort_low_callable_samples" in warnings
    assert "cohort_low_non_carriers" in warnings
    recorded = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
    assert {
        key: recorded["metrics"][key]
        for key in (
            "min_samples",
            "min_allele_count",
            "min_carriers",
            "disclosure_flagged_rows",
        )
    } == {
        "min_samples": 2,
        "min_allele_count": 2,
        "min_carriers": 1,
        "disclosure_flagged_rows": 7,
    }


@pytest.mark.parametrize("region", ["1:10", "chr1:-10"])
def test_1895_cohort_scope_uses_common_region_coordinates(cohort, tmp_path, region):
    manifest, _ = cohort
    dest = tmp_path / "scoped"
    summarize(
        CohortSummarizeParams(cohort_manifest=manifest, outdir=dest, region=region)
    )
    with (dest / "cohort.variants.tsv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    assert {(row["pos"], row["alt"]) for row in rows} == {
        ("10", "C"),
        ("10", "G"),
        ("10", "T"),
    }


def test_1288_cohort_api_bed_parquet_and_opt_in(cohort, tmp_path):
    parquet = pytest.importorskip("pyarrow.parquet")
    manifest, document = cohort
    person = document["participants"][0]
    source = tmp_path / person["variants"]["path"]
    ancestry = tmp_path / "secret-ancestry.json"
    ancestry.write_text(
        json.dumps(
            {
                "command": "ancestry admixture",
                "status": "ok",
                "inputs": [
                    {"role": "input", "fingerprint": fingerprint(source)},
                    {
                        "role": "ancestry_reference",
                        "fingerprint": "wgse-fp1:" + "a" * 64,
                    },
                ],
                "metrics": {
                    "ancestry_build": "hg38",
                    "ancestry_reference_version": "v-test",
                    "ancestry_pca_sites_fraction": 0.8,
                    **{f"ancestry_pc{i}": i / 10 for i in range(1, 11)},
                },
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    person["ancestry"] = _binding(ancestry)
    manifest.write_text(json.dumps(document), encoding="utf-8", newline="\n")
    bed = tmp_path / "secret-scope.bed"
    bed.write_text("1\t9\t10\nchr1\t19\t20\n", encoding="utf-8", newline="\n")
    dest = tmp_path / "scoped"
    result = summarize(
        CohortSummarizeParams(
            cohort_manifest=manifest,
            bed=bed,
            outdir=dest,
            table_format="parquet",
            include_identifiers=True,
            export=True,
            min_samples=2,
            min_allele_count=1,
            min_carriers=1,
        )
    )
    data = parquet.read_table(dest / "cohort.variants.parquet")
    assert data["pos"].to_pylist() == [10, 10, 10, 20]
    assert data["an"].to_pylist() == [5, 5, 5, 2]
    assert b"secret-" not in repr(data.schema.metadata).encode()
    export = parquet.read_table(dest / "cohort.variants.export.parquet")
    assert export["pos"].to_pylist() == [10, 10, 10]
    assert "an" not in export.column_names and "n_het" not in export.column_names
    assert b"secret-" not in repr(export.schema.metadata).encode()
    if os.name == "posix":
        assert (
            stat.S_IMODE((dest / "cohort.variants.export.parquet").stat().st_mode)
            & 0o077
            == 0
        )
    opted_in = next(
        item for item in result.outputs if item.role == "private_cohort_participants"
    )
    participants = json.loads(Path(opted_in.path).read_text(encoding="utf-8"))[
        "participants"
    ]
    assert participants[0]["sample"] == "secret-sample-0"
    assert participants[0]["ancestry"]["ancestry_pc10"] == 1.0
    assert participants[1]["ancestry"] is None
    assert result.metrics["ancestry_available"] == 1


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        ("build", "reference build"),
        ("fingerprint", "sha-256 mismatch"),
        ("duplicate", "duplicate"),
        ("ancestry", "ancestry result"),
        ("ref", "reference/build verification"),
        ("conflict", "conflicting normalized genotype"),
        ("caller", "mixed or mismatched callers"),
        ("remote", "must be local"),
        ("scope", "invalid assessed"),
    ],
)
def test_1288_cohort_refuses_unverifiable_bindings(cohort, tmp_path, problem, expected):
    manifest, document = cohort
    rows = document["participants"]
    if problem == "duplicate":
        rows[1]["id"] = rows[0]["id"]
    elif problem == "remote":
        rows[0]["variants"]["path"] = "https://example.invalid/secret.vcf"
    elif problem == "scope":
        path = _vcf(
            tmp_path / "secret-invalid-interval.vcf",
            rows[3]["sample"],
            "chr1\t1\t.\tA\t<NON_REF>\t.\tPASS\tEND=50\tGT:MIN_DP:GQ\t0/0:20:60\n",
            scope=True,
        )
        path.write_text(
            path.read_text(encoding="utf-8").replace("chr1:20-50", "chr1:20-19"),
            encoding="utf-8",
            newline="\n",
        )
        rows[3]["evidence"] = _binding(path)
    elif problem == "ancestry":
        path = tmp_path / "secret-ancestry.json"
        path.write_text(
            json.dumps(
                {
                    "command": "ancestry admixture",
                    "status": "ok",
                    "inputs": [
                        {
                            "role": "input",
                            "fingerprint": fingerprint(
                                tmp_path / rows[1]["variants"]["path"]
                            ),
                        }
                    ],
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
        rows[0]["ancestry"] = _binding(path)
    else:
        path = tmp_path / rows[0]["variants"]["path"]
        raw = path.read_text(encoding="utf-8")
        if problem == "conflict":
            raw = (
                raw.replace("1/.:", "0/1:")
                + raw.splitlines()[-1].replace("1/.:", "1/1:")
                + "\n"
            )
        elif problem == "ref":
            raw = raw.replace("\tA\tC,G", "\tT\tC,G")
        elif problem == "caller":
            raw = raw.replace("##DeepVariant_version=1.9", "##source=Clair3")
        else:
            raw = raw.replace("GRCh38", "GRCh37")
        path.write_text(
            raw,
            encoding="utf-8",
            newline="\n",
        )
        if problem != "fingerprint":
            rows[0]["variants"] = _binding(path)
    manifest.write_text(json.dumps(document), encoding="utf-8", newline="\n")
    dest = tmp_path / "fail"
    result = summarize(
        CohortSummarizeParams(cohort_manifest=manifest, outdir=dest), check=False
    )
    assert result.exit_code != 0
    assert result.error is not None
    assert expected in result.error.message.lower()
    assert "secret-" not in result.to_json()
    assert not (dest / "cohort.variants.tsv").exists()


def test_1288_cohort_will_not_overwrite_or_retire_a_bound_file(cohort, tmp_path):
    manifest, _ = cohort
    dest = tmp_path / "result"
    dest.mkdir()
    collision = dest / "cohort.variants.card.html"
    try:
        collision.hardlink_to(manifest)
    except OSError:
        pytest.skip("Hard links aren't available on this filesystem.")
    original = manifest.read_bytes()
    result = summarize(
        CohortSummarizeParams(cohort_manifest=manifest, outdir=dest), check=False
    )
    assert result.exit_code == 2
    assert result.error is not None and "must not overwrite" in result.error.message
    assert collision.read_bytes() == manifest.read_bytes() == original
    assert not (dest / "cohort.variants.tsv").exists()


@pytest.mark.parametrize(
    ("relationship", "estimate", "minimum", "outcome"),
    [
        ("same person", 0.99, None, "duplicate"),
        ("third-degree", 0.10, None, "warning"),
        ("third-degree", 0.10, 0.2, "no warning"),
        ("uncertain: a VCF's called sites only", 0.5, None, "no warning"),
        ("unrelated", float("nan"), None, "no warning"),
    ],
)
def test_1442_cohort_warns_only_for_assessed_relatedness(
    cohort, tmp_path, relationship, estimate, minimum, outcome
):
    manifest, document = cohort
    a, b = document["participants"][:2]
    old, b["sample"] = b["sample"], a["sample"]
    vcf_b = tmp_path / b["variants"]["path"]
    vcf_b.write_text(
        vcf_b.read_text(encoding="utf-8").replace(old, b["sample"]),
        encoding="utf-8",
        newline="\n",
    )
    b["variants"] = _binding(vcf_b)
    evidence_b = tmp_path / "secret-renamed.g.vcf"
    with gzip.open(
        tmp_path / b["evidence"]["path"], "rt", encoding="utf-8", newline=""
    ) as source:
        evidence_b.write_text(
            source.read().replace(old, b["sample"]), encoding="utf-8", newline="\n"
        )
    b["evidence"] = _binding(evidence_b)
    vcf_a = tmp_path / a["variants"]["path"]
    old_path = tmp_path / "secret-old-alias.vcf"
    label_a, label_b = f"{old_path.stem}_{a['sample']}", f"{vcf_b.stem}_{b['sample']}"
    samples = tmp_path / "secret-relate.samples.tsv"
    samples.write_text(
        "input\tsample\tsex\tsex_confidence\tcalled_sites_only\n"
        f"{old_path}\t{label_a}\tUnknown\tlow\tfalse\n"
        f"{vcf_b}\t{label_b}\tUnknown\tlow\tfalse\n",
        encoding="utf-8",
        newline="\n",
    )
    pairs = tmp_path / "secret-relate.pairs.tsv"
    pairs.write_text(
        "sample_a\tsample_b\trelationship\trelatedness\tflagged\n"
        f"{label_a}\t{label_b}\t{relationship}\t{estimate}\tfalse\n",
        encoding="utf-8",
        newline="\n",
    )
    relate = tmp_path / "secret-relate.manifest.json"
    relate.write_text(
        json.dumps(
            {
                "command": "ancestry relate",
                "status": "ok",
                "inputs": [
                    {"role": "input", "path": str(alias), "fingerprint": fingerprint(p)}
                    for alias, p in ((old_path, vcf_a), (vcf_b, vcf_b))
                ],
                "outputs": [
                    {"role": "relate_samples", "fingerprint": fingerprint(samples)},
                    {"role": "relate_pairs", "fingerprint": fingerprint(pairs)},
                ],
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    document["relatedness"] = {
        "result": _binding(relate),
        "samples": _binding(samples),
        "pairs": _binding(pairs),
    }
    manifest.write_text(json.dumps(document), encoding="utf-8", newline="\n")
    result = summarize(
        CohortSummarizeParams(
            cohort_manifest=manifest,
            outdir=tmp_path / "result",
            min_relatedness=minimum,
        ),
        check=False,
    )
    if outcome == "duplicate":
        assert (
            result.error is not None
            and "duplicate participants" in result.error.message
        )
    else:
        assert result.exit_code == 0
        assert result.metrics["samples"] == len(document["participants"])
        assert any(w.code == "cohort_relatedness_unassessed" for w in result.warnings)
        matches = [
            w for w in result.warnings if w.code == "cohort_related_participants"
        ]
        if outcome == "warning":
            assert len(matches) == 1 and matches[0].details["pairs"] == 1
        else:
            assert not matches
    assert "secret-" not in result.to_json()


def test_2181_cohort_upgrade_migration_preserves_ancestry_and_relatedness_bindings(
    cohort, tmp_path
):
    """Migrating pre-upgrade ancestry and relatedness manifests updates matching
    SHA-256 bindings in wgsextract.cohort/1 documents without weakening checksum
    validation."""
    from wgsextract_cli.core.command_migration import (
        RENAMED_COMMANDS,
        migrate_paths,
    )
    from wgsextract_cli.core.results import SCHEMA_ID as RESULT_SCHEMA

    old_ancestry = next(
        old for old, new in RENAMED_COMMANDS.items() if new == "ancestry admixture"
    )
    old_relate = next(
        old for old, new in RENAMED_COMMANDS.items() if new == "ancestry relate"
    )

    manifest, document = cohort
    person_a, person_b = document["participants"][:2]
    vcf_a = tmp_path / person_a["variants"]["path"]
    vcf_b = tmp_path / person_b["variants"]["path"]

    ancestry = tmp_path / "secret-ancestry.manifest.json"
    ancestry.write_text(
        json.dumps(
            {
                "schema": RESULT_SCHEMA,
                "command": old_ancestry,
                "status": "ok",
                "inputs": [
                    {"role": "input", "fingerprint": fingerprint(vcf_a)},
                    {
                        "role": "ancestry_reference",
                        "fingerprint": "wgse-fp1:" + "a" * 64,
                    },
                ],
                "metrics": {
                    "ancestry_build": "hg38",
                    "ancestry_reference_version": "v-test",
                    "ancestry_pca_sites_fraction": 0.8,
                    **{f"ancestry_pc{i}": i / 10 for i in range(1, 11)},
                },
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    person_a["ancestry"] = _binding(ancestry)

    samples = tmp_path / "secret-relate.samples.tsv"
    samples.write_text(
        "input\tsample\tsex\tsex_confidence\tcalled_sites_only\n"
        f"{vcf_a}\t{person_a['sample']}\tUnknown\tlow\tfalse\n"
        f"{vcf_b}\t{person_b['sample']}\tUnknown\tlow\tfalse\n",
        encoding="utf-8",
        newline="\n",
    )
    pairs = tmp_path / "secret-relate.pairs.tsv"
    pairs.write_text(
        "sample_a\tsample_b\trelationship\trelatedness\tflagged\n"
        f"{person_a['sample']}\t{person_b['sample']}\tunrelated\t0.0\tfalse\n",
        encoding="utf-8",
        newline="\n",
    )
    relate = tmp_path / "secret-relate.manifest.json"
    relate.write_text(
        json.dumps(
            {
                "schema": RESULT_SCHEMA,
                "command": old_relate,
                "status": "ok",
                "inputs": [
                    {
                        "role": "input",
                        "path": str(vcf_a),
                        "fingerprint": fingerprint(vcf_a),
                    },
                    {
                        "role": "input",
                        "path": str(vcf_b),
                        "fingerprint": fingerprint(vcf_b),
                    },
                ],
                "outputs": [
                    {"role": "relate_samples", "fingerprint": fingerprint(samples)},
                    {"role": "relate_pairs", "fingerprint": fingerprint(pairs)},
                ],
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    document["relatedness"] = {
        "result": _binding(relate),
        "samples": _binding(samples),
        "pairs": _binding(pairs),
    }
    manifest.write_text(json.dumps(document), encoding="utf-8", newline="\n")

    # Tampered cohort document with mismatched SHA-256s must NOT be silently fixed.
    tampered_manifest = tmp_path / "secret-tampered-cohort.json"
    tampered_doc = json.loads(json.dumps(document))
    tampered_doc["participants"][0]["ancestry"]["sha256"] = "0" * 64
    tampered_doc["relatedness"]["result"]["sha256"] = "f" * 64
    tampered_manifest.write_text(
        json.dumps(tampered_doc), encoding="utf-8", newline="\n"
    )

    # Pre-migration, retired commands are rejected.
    before = summarize(
        CohortSummarizeParams(cohort_manifest=manifest, outdir=tmp_path / "before"),
        check=False,
    )
    assert before.exit_code != 0

    # Migrate manifests and dependent cohort bindings.
    summary = migrate_paths([tmp_path])
    assert summary.rewritten == 3
    assert (
        json.loads(ancestry.read_text(encoding="utf-8"))["command"]
        == "ancestry admixture"
    )
    assert (
        json.loads(relate.read_text(encoding="utf-8"))["command"] == "ancestry relate"
    )

    # Valid cohort now passes full SHA-256 verification and joins both QC inputs.
    after = summarize(
        CohortSummarizeParams(
            cohort_manifest=manifest,
            outdir=tmp_path / "after",
            include_identifiers=True,
        )
    )
    assert after.exit_code == 0
    assert after.metrics["ancestry_available"] == 1
    assert any(w.code == "cohort_relatedness_unassessed" for w in after.warnings)

    # Tampered cohort still has both bad digests untouched and fails checksum validation.
    tampered_after = json.loads(tampered_manifest.read_text(encoding="utf-8"))
    assert tampered_after["participants"][0]["ancestry"]["sha256"] == "0" * 64
    assert tampered_after["relatedness"]["result"]["sha256"] == "f" * 64
    rejected = summarize(
        CohortSummarizeParams(
            cohort_manifest=tampered_manifest,
            outdir=tmp_path / "rejected",
        ),
        check=False,
    )
    assert rejected.exit_code != 0
    assert rejected.error is not None
    assert "sha-256 mismatch" in rejected.error.message.lower()


def test_relatedness_records_reject_short_rows(tmp_path):
    from wgsextract_cli.commands.cohort_inputs import Artifact
    from wgsextract_cli.commands.cohort_qc import _records

    path = tmp_path / "pairs.tsv"
    path.write_text("sample_a\tsample_b\trelationship\nAlice\tBob\n")
    with pytest.raises(ValueError):
        list(
            _records(Artifact(path, "unused"), {"sample_a", "sample_b", "relationship"})
        )
