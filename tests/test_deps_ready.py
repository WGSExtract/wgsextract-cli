"""`wgsextract tools ready -- COMMAND` (#1183, offline readiness): what a
command line needs on this computer, checked the way its run checks it, with
the evidence (versions, digests, image identity, terms) and the explicit
step that provides anything missing. It must never install, pull or
download, nor make any network request."""

import copy
import hashlib
import json
import os
import platform as _platform
import shlex
import shutil
import socket
import sys
import tempfile
import time
from argparse import Namespace
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import HOST_IS_WINDOWS, python_tool
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.htslib_helpers import needs_tools, snp_sample, write_fasta
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import install_cached_build_parser
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.api import tools
from wgsextract_cli.commands.call import deepvariant_readiness
from wgsextract_cli.core import dependency_checks, pixi_lock
from wgsextract_cli.core.dependencies import tool_versions
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.readiness import components as readiness_components
from wgsextract_cli.core.runtime import source_checkout_root
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_HOST_PLATFORM = (sys.platform, _platform.machine())
_REAL_READ_LOCKED_PACKAGES = pixi_lock.read_locked_packages
_REAL_READ_LOCKED_SIZES = pixi_lock.read_locked_environment_sizes
_LOCK_SUMMARY_MEM: dict[
    tuple[Path, pixi_lock.FileStamp],
    tuple[dict[tuple[str, str], frozenset[str]], dict[tuple[str, str], int]],
] = {}
_TOOL_VERSIONS_MEM: dict[tuple[str, ...], tuple[tuple[object, ...], str]] = {}
_PKG_EVIDENCE_MEM: dict[
    tuple[str, str, pixi_lock.FileStamp | None], dict[str, Any]
] = {}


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


def _load_checkout_lock_summary(
    lock_path: Path,
    cache_dir: Path,
    read_packages,
    read_sizes,
) -> tuple[dict[tuple[str, str], frozenset[str]], dict[tuple[str, str], int]]:
    stamp = pixi_lock.file_stamp(lock_path)
    if stamp is None:
        return read_packages(lock_path), read_sizes(lock_path)
    key = (lock_path, stamp)
    cached = _LOCK_SUMMARY_MEM.get(key)
    if cached is not None:
        return cached
    cache_file = cache_dir / "pixi-lock-summary.json"
    stamp_list = list(stamp)

    def _from_disk() -> (
        tuple[dict[tuple[str, str], frozenset[str]], dict[tuple[str, str], int]] | None
    ):
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("stamp") != stamp_list:
            return None
        packages = {
            (env, plat): frozenset(pkgs) for env, plat, pkgs in data["packages"]
        }
        sizes = {(env, plat): size for env, plat, size in data["sizes"]}
        return packages, sizes

    loaded = _from_disk()
    if loaded is None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(cache_file) + ".lock"):
            loaded = _from_disk()
            if loaded is None:
                # Populate both tables in one YAML parse via the production summary cache.
                prev_packages = pixi_lock.read_locked_packages
                prev_sizes = pixi_lock.read_locked_environment_sizes
                pixi_lock.read_locked_packages = read_packages
                pixi_lock.read_locked_environment_sizes = read_sizes
                try:
                    packages = pixi_lock.cached_locked_packages(lock_path, stamp)
                    sizes = pixi_lock.cached_locked_environment_sizes(lock_path, stamp)
                finally:
                    pixi_lock.read_locked_packages = prev_packages
                    pixi_lock.read_locked_environment_sizes = prev_sizes
                loaded = (packages, sizes)
                _atomic_write_json(
                    cache_file,
                    {
                        "stamp": stamp_list,
                        "packages": [
                            [env, plat, sorted(pkgs)]
                            for (env, plat), pkgs in packages.items()
                        ],
                        "sizes": [
                            [env, plat, size] for (env, plat), size in sizes.items()
                        ],
                    },
                )
    _LOCK_SUMMARY_MEM[key] = loaded
    return loaded


def _encode_tool_entry(
    cmd_key: tuple[str, ...], fingerprint: tuple[object, ...], version: str
) -> dict[str, Any] | None:
    if len(fingerprint) < 3 or not isinstance(fingerprint[0], Path):
        return None
    exe_stamp = fingerprint[1]
    install_stamp = fingerprint[2]
    if install_stamp is not None and (
        not isinstance(install_stamp, tuple)
        or any(type(value) is not int for value in install_stamp)
    ):
        # Pixi workspace fingerprints are structured; the disk cache decoder
        # accepts only numeric stamps. Keep their real probe results in memory.
        return None
    extras = []
    for extra in fingerprint[3:]:
        if (
            not isinstance(extra, tuple)
            or len(extra) != 2
            or not isinstance(extra[0], str)
        ):
            return None
        extras.append([extra[0], list(extra[1]) if extra[1] is not None else None])
    return {
        "key": list(cmd_key),
        "exe": str(fingerprint[0]),
        "exe_stamp": list(exe_stamp) if isinstance(exe_stamp, tuple) else None,
        "install_stamp": list(install_stamp)
        if isinstance(install_stamp, tuple)
        else None,
        "extras": extras,
        "version": version,
    }


def _decode_tool_entry(
    data: dict[str, Any],
) -> tuple[tuple[str, ...], tuple[object, ...], str] | None:
    try:
        cmd_key = tuple(str(part) for part in data["key"])
        exe = Path(data["exe"])
        exe_stamp = (
            tuple(int(x) for x in data["exe_stamp"])
            if data["exe_stamp"] is not None
            else None
        )
        install_stamp = (
            tuple(int(x) for x in data["install_stamp"])
            if data["install_stamp"] is not None
            else None
        )
        extras = tuple(
            (str(arg), tuple(int(x) for x in st) if st is not None else None)
            for arg, st in data["extras"]
        )
        version = str(data["version"])
    except (KeyError, TypeError, ValueError):
        return None
    return cmd_key, (exe, exe_stamp, install_stamp, *extras), version


def _make_checkout_lock_loaders(
    cache_dir: Path,
    lock_path: Path | None,
    read_packages,
    read_sizes,
):
    def load_packages(path: Path) -> dict[tuple[str, str], frozenset[str]]:
        if lock_path is not None and path == lock_path:
            return _load_checkout_lock_summary(
                path, cache_dir, read_packages, read_sizes
            )[0]
        return read_packages(path)

    def load_sizes(path: Path) -> dict[tuple[str, str], int]:
        if lock_path is not None and path == lock_path:
            return _load_checkout_lock_summary(
                path, cache_dir, read_packages, read_sizes
            )[1]
        return read_sizes(path)

    return load_packages, load_sizes


def _install_checkout_lock_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    checkout = source_checkout_root()
    cache_dir = shared_basetemp_cache(tmp_path_factory, "deps-ready-pixi-lock")
    lock_path = checkout / "pixi.lock" if checkout is not None else None
    load_packages, load_sizes = _make_checkout_lock_loaders(
        cache_dir, lock_path, _REAL_READ_LOCKED_PACKAGES, _REAL_READ_LOCKED_SIZES
    )
    monkeypatch.setattr(pixi_lock, "read_locked_packages", load_packages)
    monkeypatch.setattr(pixi_lock, "read_locked_environment_sizes", load_sizes)


@pytest.fixture(autouse=True)
def _cache_checkout_pixi_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    _install_checkout_lock_cache(monkeypatch, tmp_path_factory)
    install_cached_build_parser(monkeypatch)
    install_session_probe_cache(monkeypatch, tmp_path_factory)

    # Re-seed production's fingerprint-verified tool_versions cache before
    # check_all_dependencies (command_config clears tool caches on every ready()).
    versions_dir = shared_basetemp_cache(tmp_path_factory, "deps-ready-tool-versions")
    real_check_all = dependency_checks.check_all_dependencies

    def cached_check_all(*args, **kwargs):
        on_host = (sys.platform, _platform.machine()) == _HOST_PLATFORM
        if on_host:
            if not _TOOL_VERSIONS_MEM and versions_dir.is_dir():
                for entry_path in versions_dir.glob("*.json"):
                    try:
                        decoded = _decode_tool_entry(
                            json.loads(entry_path.read_text(encoding="utf-8"))
                        )
                    except (OSError, ValueError):
                        decoded = None
                    if decoded is not None:
                        _TOOL_VERSIONS_MEM[decoded[0]] = (decoded[1], decoded[2])
            for cmd_key, cached in _TOOL_VERSIONS_MEM.items():
                tool_versions.setdefault(cmd_key, cached)
        result = real_check_all(*args, **kwargs)
        if on_host and (sys.platform, _platform.machine()) == _HOST_PLATFORM:
            for cmd_key, (fingerprint, version) in list(tool_versions.items()):
                if version.startswith("Error:") or cmd_key in _TOOL_VERSIONS_MEM:
                    continue
                _TOOL_VERSIONS_MEM[cmd_key] = (fingerprint, version)
                encoded = _encode_tool_entry(cmd_key, fingerprint, version)
                if encoded is not None:
                    digest = hashlib.sha256(
                        json.dumps(encoded["key"]).encode("utf-8")
                    ).hexdigest()[:16]
                    target = versions_dir / f"{digest}.json"
                    if not target.is_file():
                        versions_dir.mkdir(parents=True, exist_ok=True)
                        with build_lock(str(target) + ".lock"):
                            if not target.is_file():
                                _atomic_write_json(target, encoded)
        return result

    monkeypatch.setattr(dependency_checks, "check_all_dependencies", cached_check_all)
    monkeypatch.setattr(
        readiness_components, "check_all_dependencies", cached_check_all
    )

    # Share read-only conda-meta package ownership lookups across xdist workers.
    pkg_dir = shared_basetemp_cache(tmp_path_factory, "deps-ready-pkg-evidence")
    real_pkg_evidence = readiness_components.package_evidence

    def cached_package_evidence(path: str, tool: str) -> dict[str, Any]:
        stamp = pixi_lock.file_stamp(Path(path))
        key = (path, tool, stamp)
        hit = _PKG_EVIDENCE_MEM.get(key)
        if hit is not None:
            return copy.deepcopy(hit)
        digest = hashlib.sha256(
            json.dumps([path, tool, list(stamp) if stamp else None]).encode("utf-8")
        ).hexdigest()[:20]
        entry = pkg_dir / f"{digest}.json"
        if entry.is_file():
            try:
                loaded = json.loads(entry.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    _PKG_EVIDENCE_MEM[key] = loaded
                    return copy.deepcopy(loaded)
            except (OSError, ValueError):
                pass
        evidence = real_pkg_evidence(path, tool)
        _PKG_EVIDENCE_MEM[key] = copy.deepcopy(evidence)
        pkg_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not entry.is_file():
                _atomic_write_json(entry, evidence)
        return evidence

    monkeypatch.setattr(
        readiness_components, "package_evidence", cached_package_evidence
    )


@pytest.fixture
def offline(monkeypatch):
    """A computer with no network: any connection attempt fails the test."""
    attempts: list[object] = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        raise OSError("the network is off")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    yield
    assert attempts == [], "tools ready tried to reach the network"


def ready(capsys, *command: str) -> tuple[int, dict]:
    """`wgsextract --json tools ready -- COMMAND`: its exit code and details."""
    capsys.readouterr()
    try:
        main(["--json", "tools", "ready", "--", *command])
        code = 0
    except SystemExit as exit_:
        code = int(exit_.code or 0)
    result = json.loads(capsys.readouterr().out)
    assert result["details"] is not None, result["error"]
    return code, result["details"]


def item(details: dict, kind: str, name: str | None = None) -> dict:
    return next(
        i
        for i in details["items"]
        if i["kind"] == kind and (name is None or i["name"] == name)
    )


@pytest.fixture(scope="module")
def _sample_template(tmp_path_factory: pytest.TempPathFactory) -> Namespace:
    cache_root = shared_basetemp_cache(tmp_path_factory, "deps-ready-sample")
    sample_dir = cache_root / "sample"
    meta_file = cache_root / "sample.meta.json"
    if not meta_file.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(meta_file) + ".lock"):
            if not meta_file.is_file():
                staging = cache_root / f"staging.{os.getpid()}"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                built = snp_sample(staging)
                if sample_dir.exists():
                    shutil.rmtree(sample_dir)
                staging.replace(sample_dir)
                _atomic_write_json(
                    meta_file,
                    {
                        "ref": Path(built.ref).name,
                        "bam": Path(built.bam).name,
                        "cram": Path(built.cram).name,
                        "calls": [list(call) for call in built.calls],
                    },
                )
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    return Namespace(
        ref=str(sample_dir / meta["ref"]),
        bam=str(sample_dir / meta["bam"]),
        cram=str(sample_dir / meta["cram"]),
        calls=[tuple(call) for call in meta["calls"]],
    )


@pytest.fixture
def sample(tmp_path: Path, _sample_template: Namespace) -> Namespace:
    src_dir = Path(_sample_template.ref).parent
    for file in src_dir.iterdir():
        if file.is_file():
            shutil.copy2(file, tmp_path / file.name)
    return Namespace(
        ref=str(tmp_path / Path(_sample_template.ref).name),
        bam=str(tmp_path / Path(_sample_template.bam).name),
        cram=str(tmp_path / Path(_sample_template.cram).name),
        calls=list(_sample_template.calls),
    )


@pytest.mark.parametrize(
    ("source", "suffix", "tools"),
    [
        ("ftdna", None, set()),
        ("ftdna", ".vcf", set()),
        ("ftdna", ".vcf.gz", set()),
        ("ftdna", ".BCF", {"bcftools"}),
        ("generic", ".vcf", {"bcftools", "tabix"}),
    ],
)
def test_vcf_repair_readiness_reports_tools_for_source_and_input(
    offline, tmp_path, capsys, source, suffix, tools
):
    config = tmp_path / "config.toml"
    config.write_text('default_input_vcf = "unused.bcf"\n', encoding="utf-8")
    argv = ["--config", str(config), "vcf", "repair", "--source", source]
    if suffix is not None:
        vcf = tmp_path / f"sample{suffix}"
        vcf.touch()
        argv.extend(("--vcf-input", str(vcf)))

    _, details = ready(capsys, *argv)

    assert {i["name"] for i in details["items"] if i["kind"] == "tool"} == tools
    if source == "ftdna":
        assert [i["path"] for i in details["items"] if i["kind"] == "input"] == (
            [str(vcf)] if suffix is not None else []
        )
        assert not {"index", "reference", "coverage"} & {
            i["kind"] for i in details["items"]
        }


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_a_samtools_bcftools_call_is_ready_offline(offline, sample, capsys):
    code, details = ready(
        capsys, "call", "small", "--input", sample.bam, "--ref", sample.ref
    )

    assert (code, details["status"], details["blocking"]) == (0, "ready", [])
    tools = {i["name"]: i for i in details["items"] if i["kind"] == "tool"}
    assert set(tools) == {"bcftools", "samtools", "tabix"}
    assert all(t["status"] == "runnable" and t["version"] for t in tools.values())
    assert all("terms" in t["evidence"] for t in tools.values())
    reference = item(details, "reference")
    assert reference["status"] == "runnable"
    assert reference["evidence"]["chosen"] is True
    assert item(details, "index", "ref.fa.fai")["status"] == "runnable"
    assert item(details, "index", "s.bam.bai")["status"] == "runnable"


@needs_tools("samtools", "bcftools", "bgzip", "tabix")
def test_1183_reports_the_vcf_reference_found_by_ref_needs(offline, tmp_path, capsys):
    library = tmp_path / "references"
    vcf = tmp_path / "sample.vcf"
    header = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t2\t.\tA\tG\t.\tPASS\t.\n"
    )
    command = ("consensus", "apply", "--vcf-input", str(vcf), "--ref", str(library))

    def write_vcf(length: int) -> None:
        vcf.write_text(
            header.replace("#CHROM", f"##contig=<ID=chr1,length={length}>\n#CHROM"),
            encoding="utf-8",
            newline="\n",
        )

    write_vcf(248956422)
    code, details = ready(capsys, *command)
    assert code == 3
    missing = item(details, "reference")
    assert missing["status"] == "missing"
    assert missing["fix_arguments"] == [
        "ref",
        "get",
        "hg38",
        "--ref",
        str(library),
    ]

    fasta = write_fasta(library / "genomes" / "test.fa", {"chr1": "AAAA"})
    write_vcf(4)
    code, details = ready(capsys, *command)
    assert code == 0
    assert item(details, "reference")["path"] == str(fasta)


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_stale_and_missing_indexes_block_and_name_their_offline_fix(
    offline, sample, capsys
):
    bai, fai = Path(f"{sample.bam}.bai"), Path(f"{sample.ref}.fai")
    hour_ago = time.time() - 3600
    os.utime(bai, (hour_ago, hour_ago))
    fai.unlink()

    code, details = ready(
        capsys, "call", "small", "--input", sample.bam, "--ref", sample.ref
    )

    assert (code, details["status"]) == (3, "not_ready")
    assert set(details["blocking"]) == {"s.bam.bai", "ref.fa.fai"}
    stale, missing = (
        item(details, "index", "s.bam.bai"),
        item(details, "index", "ref.fa.fai"),
    )
    assert (stale["status"], missing["status"]) == ("stale", "missing")
    # Without a .fai the reference's fit to the input can't be read.
    assert item(details, "reference")["status"] == "unverified"

    for fix in (stale["fix_arguments"], missing["fix_arguments"]):
        main(fix)
    code, details = ready(
        capsys, "call", "small", "--input", sample.bam, "--ref", sample.ref
    )
    assert (code, details["status"]) == (0, "ready")


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_api_and_cli_report_the_same_readiness(offline, sample, capsys):
    command = ("call", "small", "--input", sample.bam, "--ref", sample.ref)

    _, cli = ready(capsys, *command)
    api = tools.ready(tools.ToolsReadyParams(command_line=command)).details

    assert api == cli


def test_1183_the_server_does_not_offer_deps_ready():
    """The command line names host paths a server's folder checks can't vet."""
    from wgsextract_cli.server.operation_specs import spec_operations as operations

    assert "tools/ready" not in operations()
    assert "tools/check" in operations()


@needs_tools("samtools")
def test_1183_a_cram_without_its_genome_names_the_explicit_download(
    offline, tmp_path, capsys
):
    from tests.test_ref_needs import HS37D5_LIKE, _cram

    library = tmp_path / "reference"
    (library / "genomes").mkdir(parents=True)
    config = tmp_path / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    cram = _cram(tmp_path, HS37D5_LIKE)

    code, details = ready(capsys, "--config", str(config), "inspect", "--input", cram)

    reference = item(details, "reference")
    assert (code, reference["status"], reference["blocking"]) == (3, "missing", True)
    # The install goes into the library of the config the command was checked with.
    assert reference["fix_arguments"] == [
        "--config", str(config.resolve()), "ref", "get", "hs37d5",
    ]  # fmt: skip
    assert list((library / "genomes").iterdir()) == []


def test_1183_a_download_command_is_not_ready_offline(offline, capsys):
    code, details = ready(capsys, "data", "get", "cytobands")

    assert code == 3
    assert item(details, "network")["status"] == "unsupported"


def test_1183_remote_inputs_and_credentials_are_redacted(offline, capsys):
    url = "https://reader:hunter2@example.org/s.bam?X-Amz-Signature=abc123"

    code, details = ready(capsys, "inspect", "build", "--input", url)

    text = json.dumps(details)
    assert "hunter2" not in text and "abc123" not in text
    remote = item(details, "input")
    assert (code, remote["status"]) == (3, "unsupported")


def test_1183_absent_java_blocks_mt_haplogroups(
    sample, offline, fake_pixi, monkeypatch, tmp_path_factory, capsys
):
    """Only the host's own programs, none of them Java."""
    # fast_fake_pixi overwrites read_locked_environment_sizes; restore the shared cache.
    _install_checkout_lock_cache(monkeypatch, tmp_path_factory)
    code, details = ready(capsys, "lineage", "mt", "--input", sample.bam)

    java = item(details, "tool", "java")
    assert (code, java["status"], java["blocking"]) == (3, "missing", True)
    assert "java" in details["blocking"]


def test_1183_unparseable_command_lines_are_usage_errors(capsys):
    capsys.readouterr()
    with pytest.raises(SystemExit) as exit_:
        main(["tools", "ready", "--", "call", "small", "--no-such-option"])
    assert exit_.value.code == 2


def test_1183_clair3_names_hosts_it_cant_run_on(offline, monkeypatch, capsys, sample):
    """An Intel Mac: Bioconda has no Clair3 2.x for it."""
    import platform

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")

    code, details = ready(
        capsys, "call", "small", "--caller", "clair3", "--input", sample.bam
    )

    clair3_host = item(details, "platform", "Clair3 host")
    assert (code, clair3_host["status"]) == (3, "unsupported")
    assert "Apple Silicon" in clair3_host["detail"]


@pytest.mark.skipif(os.name != "nt", reason="requires a native Windows host")
def test_1183_clair3_readiness_recommends_wsl2_on_native_windows(
    offline, capsys, tmp_path
):
    code, details = ready(
        capsys,
        "call",
        "small",
        "--caller",
        "clair3",
        "--input",
        str(tmp_path / "reads.bam"),
    )

    clair3_host = item(details, "platform", "Clair3 host")
    assert (code, clair3_host["status"]) == (3, "unsupported")
    assert clair3_host["blocking"] is True
    assert "WSL2" in clair3_host["detail"]


# Copilot review round 1 on PR #1371 ------------------------------------------


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_a_samtools_older_than_the_minimum_is_incompatible(
    offline, sample, tmp_path, monkeypatch, capsys
):
    """samtools 1.9 runs, but `call small` refuses anything before 1.10."""
    from wgsextract_cli.core.dependencies import clear_tool_caches

    bindir = tmp_path / "old"
    output = "samtools 1.9\nUsing htslib 1.9"
    if not HOST_IS_WINDOWS:
        bindir.mkdir(parents=True, exist_ok=True)
        tool = bindir / "samtools"
        tool.write_text(
            f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(output)}\n", encoding="utf-8"
        )
        tool.chmod(0o755)
    else:
        python_tool(bindir, "samtools", f"print({output!r})")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()

    code, details = ready(capsys, "call", "small", "--input", sample.bam)

    samtools = item(details, "tool", "samtools")
    assert (code, samtools["status"], samtools["blocking"]) == (3, "incompatible", True)
    assert "1.10 or newer" in samtools["detail"]


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_deepvariant_gvcf_evidence_needs_bcftools(
    offline, sample, monkeypatch, capsys
):
    real_dv_items = deepvariant_readiness.deepvariant_items
    seen: dict[tuple[object, ...], list] = {}

    def reuse_dv_items(params, reference):
        key = (params.model_type, params.gpu, params.checkpoint, reference)
        if key not in seen:
            seen[key] = real_dv_items(params, reference)
        return copy.deepcopy(seen[key])

    monkeypatch.setattr(deepvariant_readiness, "deepvariant_items", reuse_dv_items)
    command = (
        "call",
        "small",
        "--caller",
        "deepvariant",
        "--input",
        sample.bam,
        "--ref",
        sample.ref,
    )

    _, plain = ready(capsys, *command)
    _, gvcf = ready(capsys, *command, "--reference-evidence", "gvcf")

    def tools(details: dict) -> set[str]:
        return {i["name"] for i in details["items"] if i["kind"] == "tool"}

    assert "bcftools" not in tools(plain)
    assert "bcftools" in tools(gvcf)


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_checking_a_genome_command_line_writes_nothing_in_its_folder(
    offline, sample, tmp_path, capsys
):
    import shutil

    genome = tmp_path / "genomes" / "A"
    genome.mkdir(parents=True)
    shutil.copy(sample.bam, genome / "a.bam")
    shutil.copy(f"{sample.bam}.bai", genome / "a.bam.bai")
    config = tmp_path / "config.toml"
    config.write_text(
        f"mygenomes_library = {json.dumps(str(genome.parent))}\n", encoding="utf-8"
    )

    code, details = ready(
        capsys, "--config", str(config), "inspect", "build", "--genome", "A"
    )

    assert code == 0
    assert item(details, "input")["path"] == str(genome / "a.bam")
    assert sorted(p.name for p in genome.iterdir()) == ["a.bam", "a.bam.bai"]


@pytest.fixture
def vcf_and_clinvar(tmp_path):
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=3000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t1000\t.\tT\tA\t50\tPASS\t.\n",
        encoding="utf-8",
    )
    clinvar = tmp_path / "clinvar.vcf"
    clinvar.write_text(vcf.read_text(encoding="utf-8"), encoding="utf-8")
    return vcf, clinvar


def test_1183_clinvar_without_a_reference_fasta_is_not_ready(
    offline, vcf_and_clinvar, capsys
):
    """ClinVar matching refuses to run without the VCF's reference FASTA."""
    vcf, clinvar = vcf_and_clinvar

    code, details = ready(
        capsys,
        "annotate",
        "clinvar",
        "--vcf-input",
        str(vcf),
        "--clinvar-file",
        str(clinvar),
    )

    reference = item(details, "reference")
    assert (code, reference["status"], reference["blocking"]) == (3, "missing", True)


def test_1183_a_local_vcf_input_is_read_instead_of_a_remote_input(
    offline, vcf_and_clinvar, capsys
):
    vcf, clinvar = vcf_and_clinvar

    _, details = ready(
        capsys, "annotate", "clinvar", "--input", "https://example.org/other.vcf.gz",
        "--vcf-input", str(vcf), "--clinvar-file", str(clinvar),
    )  # fmt: skip

    inputs = [i for i in details["items"] if i["kind"] == "input"]
    assert inputs[0]["path"] == str(vcf)
    assert not [i for i in inputs if i["status"] == "unsupported"]


def test_1183_a_missing_fastq_blocks_fastp(offline, tmp_path, capsys):
    code, details = ready(
        capsys, "qc", "fastp", "--r1", str(tmp_path / "absent_R1.fastq.gz")
    )

    fastq = item(details, "input", str(tmp_path / "absent_R1.fastq.gz"))
    assert (code, fastq["status"], fastq["blocking"]) == (3, "missing", True)


@needs_tools("samtools")
def test_1183_a_stale_index_doesnt_block_the_command_that_rebuilds_it(
    offline, sample, capsys
):
    hour_ago = time.time() - 3600
    os.utime(f"{sample.bam}.bai", (hour_ago, hour_ago))

    code, details = ready(capsys, "reads", "index", "--input", sample.bam)

    index = item(details, "index", "s.bam.bai")
    assert (code, index["status"], index["blocking"]) == (0, "stale", False)


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_a_reference_with_other_sequences_of_the_same_lengths_is_incompatible(
    offline, sample, capsys
):
    """The callers' reference check compares the M5 checksums both
    dictionaries record, not only names and lengths."""
    from wgsextract_cli.core.ref_library.assets import reference_dict_path
    from wgsextract_cli.core.utils import run_command

    header = Path(sample.bam).with_suffix(".header.sam")
    lines = run_command(
        ["samtools", "view", "-H", sample.bam], capture_output=True
    ).stdout.splitlines()
    header.write_text(
        "\n".join(f"{line}\tM5:{'b' * 32}" if line.startswith("@SQ") else line
                  for line in lines) + "\n", encoding="utf-8"
    )  # fmt: skip
    bam = Path(sample.bam).with_name("m5.bam")
    with open(bam, "wb") as out:
        run_command(["samtools", "reheader", str(header), sample.bam], stdout=out)
    run_command(["samtools", "index", str(bam)])
    Path(reference_dict_path(sample.ref)).write_text(
        f"@HD\tVN:1.0\n@SQ\tSN:chr1\tLN:3000\tM5:{'a' * 32}\n", encoding="utf-8"
    )

    code, details = ready(
        capsys, "call", "small", "--input", str(bam), "--ref", sample.ref
    )

    reference = item(details, "reference")
    assert (code, reference["status"], reference["blocking"]) == (
        3,
        "incompatible",
        True,
    )


@needs_tools("samtools", "bcftools", "tabix")
def test_1183_an_ordinary_gzip_reference_isnt_required_to_have_an_fai(
    offline, sample, capsys
):
    import gzip

    plain = Path(sample.ref)
    packed = plain.with_name("plain.fa.gz")
    packed.write_bytes(gzip.compress(plain.read_bytes()))

    code, details = ready(
        capsys,
        "call",
        "small",
        "--caller",
        "clair3",
        "--input",
        sample.bam,
        "--ref",
        str(packed),
    )

    index = item(details, "index", "plain.fa.gz.fai")
    assert (index["status"], index["blocking"]) == ("unverified", False)
    assert item(details, "reference")["status"] == "runnable"


def test_2181_tools_check_gatk_reports_not_ready_on_linux_arm64(
    offline, monkeypatch, capsys
):
    import platform

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")

    code, details = ready(capsys, "tools", "check", "--tool", "gatk")

    assert code == 3
    assert details["status"] == "not_ready"
    platform_item = item(details, "platform")
    assert (platform_item["status"], platform_item["blocking"]) == ("unsupported", True)
    assert "Linux ARM64" in platform_item["detail"]


def test_2181_dense_sa_readiness_checks_wgse_bwa_only_for_build(
    offline, tmp_path, monkeypatch, capsys
):
    from wgsextract_cli.core import dense_suffix_array
    from wgsextract_cli.core.alignment.bwa_index import INDEX_SUFFIXES
    from wgsextract_cli.core.native_aligners import NativeAlignerUnusable

    fasta = write_fasta(tmp_path / "hs38.fa", {"chr1": "ACGT" * 20})
    Path(f"{fasta}.fai").write_text("chr1\t80\t6\t80\t81\n", encoding="utf-8")
    for suffix in INDEX_SUFFIXES:
        Path(f"{fasta}{suffix}").write_bytes(b"idx")

    def missing_wgse_bwa():
        raise NativeAlignerUnusable("wgse-bwa isn't installed")

    monkeypatch.setattr(dense_suffix_array, "build", missing_wgse_bwa)

    # Build mode requires a usable wgse-bwa and reports not_ready when absent.
    build_code, build_details = ready(
        capsys, "ref", "index", "--dense-sa", "--ref", str(fasta)
    )
    assert build_code == 3
    assert build_details["status"] == "not_ready"
    bwa_item = item(build_details, "tool", "wgse-bwa")
    assert (bwa_item["status"], bwa_item["blocking"]) == ("missing", True)
    assert "isn't installed" in bwa_item["detail"]

    # List and delete modes remain tool-free and ready offline without wgse-bwa.
    for mode in ("--list", "--delete"):
        mode_code, mode_details = ready(
            capsys, "ref", "index", "--dense-sa", mode, "--ref", str(fasta)
        )
        assert mode_code == 0, mode_details
        assert all(i["kind"] != "tool" for i in mode_details["items"])


def test_2970_tool_cache_declines_nested_pixi_install_stamps(tmp_path: Path) -> None:
    stamp = (1, 2, 3, 4, 5)
    fingerprint = (tmp_path / "pixi", stamp, (tmp_path / "prefix", stamp))

    assert _encode_tool_entry(("pixi", "run", "clair3"), fingerprint, "2.0.6") is None


def test_2970_tool_cache_round_trips_supported_integer_install_stamps(
    tmp_path: Path,
) -> None:
    stamp = (1, 2, 3, 4, 5)
    command = ("tool", "--version")
    fingerprint = (tmp_path / "tool", stamp, stamp)

    entry = _encode_tool_entry(command, fingerprint, "1.0")

    assert entry is not None
    assert _decode_tool_entry(json.loads(json.dumps(entry))) == (
        command,
        fingerprint,
        "1.0",
    )


def test_2969_ready_hides_unknown_version_without_losing_runnable(monkeypatch):
    from wgsextract_cli.commands import _readiness
    from wgsextract_cli.core.readiness.model import Report

    row = {
        "name": "fastp",
        "path": "/bin/fastp",
        "version": "Unknown",
        "runtime": "native",
        "alt_env": None,
    }
    monkeypatch.setattr(
        readiness_components,
        "check_all_dependencies",
        lambda *args: {"optional": [row]},
    )
    monkeypatch.setattr(readiness_components, "package_evidence", lambda *args: {})
    native = readiness_components.tool_item("fastp")
    report = Report(
        "qc fastp", ["qc", "fastp"], {"os": "Linux", "machine": "aarch64"}, [native]
    )
    monkeypatch.setattr(_readiness, "inspect_command", lambda argv: report)

    result = tools.ready(tools.ToolsReadyParams(command_line=["qc", "fastp"]))

    assert "runnable     tool       fastp" in result.text.splitlines()
    assert result.details["items"][0]["version"] == "Unknown"
    assert result.details["items"][0]["status"] == "runnable"


def test_ready_keeps_report_on_unreadable_annotation_header(offline, tmp_path, capsys):
    source = tmp_path / "broken.vcf.gz"
    source.write_bytes(b"unreadable")
    _, details = ready(
        capsys,
        "annotate",
        "clinvar",
        "--vcf-input",
        str(source),
        "--ref",
        str(tmp_path),
    )
    assert item(details, "input")["name"] == str(source)
