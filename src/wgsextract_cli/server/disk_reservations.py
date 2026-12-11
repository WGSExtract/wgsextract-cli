"""Best-effort disk budgets for active jobs. Nothing is allocated on disk."""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.core.alignment.profiles import resolve_alignment_output
from wgsextract_cli.core.alignment.samtools_commands import sort_memory
from wgsextract_cli.core.config import typed_settings
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.ref_library.assets import is_fasta_path
from wgsextract_cli.core.temp_directory import configured_temp_directory
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.vcf_repair import (
    new_copy_disk_components,
    sort_disk_components,
)

from .job_paths import output_folder
from .operation_lookup import Operation

VolumeKey = tuple[str, str | int]
_INLINE_OUTPUT = frozenset({"reads/index", "bam/to-bam", "bam/to-cram", "vcf/compress"})
_LONG_READ_PLATFORMS = frozenset({"hifi", "pacbio", "clr", "ont", "nanopore"})
_ALIGNMENT_PLANS = frozenset({"align", "realign"})
_ALIGNMENT_OPS = frozenset({"reads/align", "reads/realign"})


@dataclass(frozen=True)
class DiskAmount:
    known: int = 0
    unknown_jobs: int = 0

    @property
    def total(self) -> int | None:
        return None if self.unknown_jobs else self.known

    def __add__(self, other: DiskAmount) -> DiskAmount:
        return DiskAmount(
            self.known + other.known, self.unknown_jobs + other.unknown_jobs
        )


@dataclass(frozen=True)
class DiskPlan:
    amounts: dict[VolumeKey, DiskAmount]
    unknown_device: bool = False


class VolumeLookup:
    def __init__(self) -> None:
        self.mounts: list[tuple[Path, str | None]] = []
        if sys.platform == "linux":
            import psutil

            try:
                self.mounts = sorted(
                    (
                        (
                            Path(part.mountpoint),
                            part.device if part.fstype == "btrfs" else None,
                        )
                        for part in psutil.disk_partitions(all=True)
                    ),
                    key=lambda mount: len(mount[0].parts),
                    reverse=True,
                )
            except (OSError, psutil.Error):
                pass

    def of(self, path: str | Path) -> VolumeKey | None:
        """Resolve not-yet-created output directories against their first ancestor."""
        if not path or is_network_path(str(path)):
            return None
        try:
            current = Path(path).resolve()
            if is_network_path(str(current)):
                return None
            while True:
                try:
                    device = current.stat().st_dev
                    break
                except FileNotFoundError:
                    if current.parent == current:
                        return None
                    current = current.parent
        except (OSError, RuntimeError, ValueError):
            return None
        # Btrfs's st_dev and statfs FSID are per subvolume, not capacity pool.
        source = next(
            (name for mount, name in self.mounts if current.is_relative_to(mount)), None
        )
        return ("btrfs", source) if source else ("device", device)


def _alignment_mode(params: Mapping[str, Any]) -> tuple[str, str | None] | None:
    aligner = params.get("aligner") or "auto"
    platform = params.get("platform")
    preset = params.get("preset")
    long_read = (
        params.get("long_read")
        or platform in _LONG_READ_PLATFORMS
        or preset not in {None, "sr"}
    )
    if params.get("gpu") or platform == "ultima" or aligner in {"pbmm2", "bonefish"}:
        return None
    if aligner == "auto" and platform in {"pacbio", "hifi", "clr"}:
        return None  # The worker may select pbmm2 based on local tools.
    if long_read or aligner == "minimap2" or (aligner == "auto" and preset == "sr"):
        if aligner not in {"auto", "minimap2"}:
            return None
        if preset == "ccs":
            preset = "map-hifi"
        elif preset == "subread":
            preset = "map-pb"
        return "minimap2", preset or {
            "ont": "map-ont",
            "nanopore": "map-ont",
            "pacbio": "map-hifi",
            "hifi": "map-hifi",
            "clr": "map-pb",
        }.get(platform or "", "map-pb" if long_read else "sr")
    if aligner == "auto" and not params.get("r2") and platform is None:
        return None  # A single input can be identified as long reads by the worker.
    return ("bwa" if aligner == "auto" else aligner), None


def _explicit_reference(params: Mapping[str, Any]) -> str | None:
    ref = params.get("ref")
    if isinstance(ref, str) and not is_network_path(ref) and is_fasta_path(ref):
        return ref
    return None


def _vcf_sort_disk_plan(
    params: Mapping[str, Any],
    outdir: str,
    temp: str | None,
    volumes: VolumeLookup,
) -> DiskPlan | None:
    source = params.get("vcf_input") or params.get("input")
    if not isinstance(source, str) or is_network_path(source):
        return None
    path = Path(source)
    output = params.get("output")
    dest_folder = (
        path.parent
        if params.get("new_copy") is True
        else Path(output).parent
        if isinstance(output, str) and output
        else Path(outdir)
        if outdir
        else path.parent
    )
    out_device = volumes.of(dest_folder)
    temp_device = volumes.of(temp) if temp else out_device
    if out_device is None or temp_device is None:
        return None
    components = sort_disk_components(path)
    if components is None:
        return DiskPlan(
            {device: DiskAmount(unknown_jobs=1) for device in {out_device, temp_device}}
        )
    out_bytes = components["output"] + components["indexes"]
    temp_bytes = components["temporary"]
    if out_device == temp_device:
        return DiskPlan({out_device: DiskAmount(out_bytes + temp_bytes)})
    return DiskPlan(
        {
            out_device: DiskAmount(out_bytes),
            temp_device: DiskAmount(temp_bytes),
        }
    )


def _individual_plans(
    op: Operation,
    params: Mapping[str, Any],
    outdir: str,
    temp: str | None,
    volumes: VolumeLookup,
) -> DiskPlan | None:
    if op.name == "vcf/compress" and params.get("new_copy") is True:
        source = params.get("vcf_input") or params.get("input")
        if isinstance(source, str) and not is_network_path(source):
            path = Path(source)
            if (device := volumes.of(path.parent)) is not None:
                components = new_copy_disk_components(path)
                amount = (
                    DiskAmount(sum(components.values()))
                    if components
                    else DiskAmount(unknown_jobs=1)
                )
                return DiskPlan({device: amount})
        return None
    if op.name == "vcf/sort":
        return _vcf_sort_disk_plan(params, outdir, temp, volumes)
    name: Literal["sort", "align", "realign", "to-bam", "to-cram"]
    extract_fastq = False
    aligner, preset = "bwa", None
    if op.name == "reads/sort":
        name = "sort"
        paths = [params.get("input")]
        format_ = Path(paths[0]).suffix[1:].upper() if isinstance(paths[0], str) else ""
        if format_ not in {"BAM", "CRAM"}:
            return None
    elif op.name == "bam/to-bam":
        name, format_, paths = "to-bam", "BAM", [params.get("input")]
    elif op.name == "bam/to-cram":
        name, format_, paths = "to-cram", "CRAM", [params.get("input")]
    elif op.name in {"reads/align", "reads/realign"}:
        name = "align" if op.name == "reads/align" else "realign"
        mode = _alignment_mode(params)
        if mode is None:
            return None
        aligner, preset = mode
        if sys.platform == "darwin" and aligner in {"bwa", "bwa-mem2", "bwa-mem3"}:
            return None  # The worker may stage native Metal checkpoints.
        paths = [params.get("r1"), params.get("r2")]
        if name == "align" and str(paths[0]).lower().endswith((".bam", ".cram")):
            return None  # The worker must first decide how to extract reads.
        if not paths[0] and name == "realign":
            # The worker can choose streaming, tagged extraction or a chunk
            # workspace on the output disk only after input inspection.
            if aligner == "minimap2" or params.get("platform") is None:
                return None
            paths = [params.get("input")]
            extract_fastq = True
        format_, _ = resolve_alignment_output(
            params.get("format"),
            params.get("output_profile"),
            typed_settings().output_profile,
        )
    else:
        return None
    inputs = [path for path in paths if isinstance(path, str) and path]
    if not inputs or not outdir or any(is_network_path(p) for p in inputs):
        return None
    threads = params.get("threads")
    memory = params.get("memory")
    if (name == "sort" or name in _ALIGNMENT_PLANS) and (not threads or not memory):
        return None  # The worker resolves automatic resource limits.
    if name == "sort":
        memory = sort_memory(
            str(threads),
            str(memory),
            input_bytes=Path(inputs[0]).stat().st_size,
            log=False,
        )
    from wgsextract_cli.core.resource_estimates import estimate_resources

    keep_fastq = bool(params.get("keep_fastq"))
    plan = estimate_resources(
        name,
        input_paths=inputs,
        output_dir=outdir,
        temp_dir=temp,
        output_format=format_,
        threads=str(threads or 1),
        memory=str(memory or "512M"),
        aligner=aligner,
        preset=preset,
        region=params.get("region"),
        extract_fastq=extract_fastq,
        keep_fastq=keep_fastq,
        fastq_dir=outdir if keep_fastq else temp,
        reference=_explicit_reference(params),
    )
    amounts: dict[VolumeKey, DiskAmount] = {}
    unknown_device = False
    for resource in plan.resources:
        if resource.resource != "disk":
            continue
        if not resource.paths:
            unknown_device |= resource.estimated_bytes is None
            continue
        devices = {volumes.of(path) for path in resource.paths}
        if len(devices) != 1 or None in devices:
            unknown_device = True
            continue
        device = next(iter(devices))
        assert device is not None
        estimated = resource.estimated_bytes
        amount = (
            DiskAmount(sum(resource.components.values()), 1)
            if estimated is None
            else DiskAmount(estimated)
        )
        total = amounts.get(device, DiskAmount()) + amount
        amounts[device] = DiskAmount(total.known, min(1, total.unknown_jobs))
    return DiskPlan(amounts, unknown_device) if amounts or unknown_device else None


def estimate_job_disk(
    op: Operation,
    params: Mapping[str, Any],
    default_outdir: str | None,
    write_folders: Iterable[str],
) -> DiskPlan:
    if params.get("dry_run"):
        return DiskPlan({})
    temp = None if op.name in _INLINE_OUTPUT else configured_temp_directory()
    if temp and is_network_path(temp):
        return DiskPlan({}, unknown_device=True)
    volumes = VolumeLookup()
    try:
        estimate = _individual_plans(
            op, params, output_folder(op, params, default_outdir), temp, volumes
        )
    except (OSError, ValueError, OverflowError, UsageError):
        estimate = None
    if estimate is not None:
        return estimate
    destinations = {folder for folder in write_folders if folder}
    unknown_reference = False
    if op.name in _ALIGNMENT_OPS:
        if reference := _explicit_reference(params):
            destinations.add(str(Path(reference).parent))
        else:
            unknown_reference = True
    if temp:
        destinations.add(temp)
    devices = {volumes.of(folder) for folder in destinations}
    return DiskPlan(
        {
            device: DiskAmount(unknown_jobs=1)
            for device in devices
            if device is not None
        },
        unknown_reference or not destinations or None in devices,
    )


class ReservationLedger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, DiskPlan] = {}

    def start(self, job_id: str) -> None:
        with self._lock:
            self._active[job_id] = DiskPlan({}, unknown_device=True)

    def publish(self, job_id: str, estimate: DiskPlan) -> None:
        with self._lock:
            if job_id in self._active:
                self._active[job_id] = estimate

    def finish(self, job_id: str) -> None:
        with self._lock:
            self._active.pop(job_id, None)

    def snapshot(self) -> tuple[dict[VolumeKey, DiskAmount], DiskAmount]:
        with self._lock:
            by_device: dict[VolumeKey, DiskAmount] = {}
            unknown = 0
            for plan in self._active.values():
                unknown += int(plan.unknown_device)
                for device, amount in plan.amounts.items():
                    contribution = (
                        DiskAmount(amount.known) if plan.unknown_device else amount
                    )
                    by_device[device] = (
                        by_device.get(device, DiskAmount()) + contribution
                    )
            return by_device, DiskAmount(unknown_jobs=unknown)
