"""#2291: preflight's reference probe selects the FASTA the worker uses.

One seeded differential test over generated reference libraries: duplicate
SN/LN dictionaries with different M5s, MD5 overrides in the input header,
VCFs whose header may name no build, oversized indexes, folders of more than
256 entries and online-only placeholders. Preflight may name only the
worker's FASTA, or report a probe bound it reached; never another FASTA, or
none when the worker has one.
A failure prints its seed and layout; ``_disagreements([seed], ...)``
replays it.
"""

from __future__ import annotations

import builtins
import io
import os
import random
import shutil
import stat
import subprocess
import sys
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.api._params import with_config_defaults
from wgsextract_cli.commands._extract_helpers import base_args
from wgsextract_cli.commands.inspect.reference_choice import run_info_reference
from wgsextract_cli.core import config, process_registry, runtime
from wgsextract_cli.core import paths as core_paths
from wgsextract_cli.core.alignment.metadata import get_bam_header
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.paths import is_cloud_offline_path
from wgsextract_cli.core.ref_library.assets import (
    MAX_INDEX_BYTES,
    ReferenceProbe,
    reference_dict_path,
    reference_genomes_dir,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.bounded import ProbedReference
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.variant_files import calculate_bam_md5, is_vcf_path
from wgsextract_cli.core.vcf_repair import probe_vcf_header
from wgsextract_cli.core.y_lineage_gate import resolve_y_lineage_reference
from wgsextract_cli.server.job_paths import online_only_input_entries
from wgsextract_cli.server.operation_specs import spec_operations as operations
from wgsextract_cli.server.path_guard import PathGuard, params_from_json
from wgsextract_cli.server.reference_probe import (
    local_reference,
    y_mt_reference,
)

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_HEADER_LOCK = threading.Lock()

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def _install_fast_samtools_header(monkeypatch: pytest.MonkeyPatch) -> Any | None:
    """Serve exact ``samtools view -H <bam>`` queries in-process via pysam."""
    if _pysam is None:
        return None
    configured = get_tool_path("samtools")
    if not configured or not cacheable_tool(configured):
        return None
    try:
        samtools_expected = Path(configured).resolve()
    except OSError:
        return None
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if len(cmd) == 4 and isinstance(cmd[0], str):
            exe = cmd[0]
            sub, flag, target_arg = cmd[1], cmd[2], cmd[3]
            cwd = kwargs.get("cwd")
            stdin = kwargs.get("stdin")
            env = kwargs.get("env")
            same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
            compatible_stdin = stdin in (None, subprocess.DEVNULL)
            if (
                same_cwd
                and compatible_stdin
                and isinstance(env, Mapping)
                and isinstance(env.get("PATH"), str)
                and sub == "view"
                and flag == "-H"
                and isinstance(target_arg, (str, os.PathLike))
            ):
                path_env = env["PATH"]
                target = str(target_arg)
                if target and not target.startswith("-") and target.endswith(".bam"):
                    try:
                        candidate = (
                            shutil.which(exe, path=path_env)
                            if os.sep not in exe and "/" not in exe
                            else exe
                        )
                        matches = bool(
                            candidate and Path(candidate).resolve() == samtools_expected
                        )
                    except OSError:
                        matches = False
                    if matches:
                        try:
                            with _PYSAM_HEADER_LOCK:
                                with _pysam.AlignmentFile(target, "rb") as af:
                                    header_text = str(af.header)
                        except Exception:
                            header_text = None
                        if header_text is not None:
                            cmd_list = [str(part) for part in cmd]
                            text = bool(kwargs.get("text") or kwargs.get("encoding"))
                            stdout_target = kwargs.get("stdout")
                            stderr_target = kwargs.get("stderr")
                            if stderr_target == subprocess.STDOUT:
                                stderr_target = None
                            out_stream, out_data = _deliver_stream(
                                stdout_target,
                                header_text,
                                text=text,
                                fallback_stream=None,
                            )
                            err_stream, err_data = _deliver_stream(
                                stderr_target,
                                "",
                                text=text,
                                fallback_stream=None,
                            )
                            return _CompletedProcess(
                                cmd_list,
                                0,
                                out_stream,
                                err_stream,
                                stdout_data=out_data,
                                stderr_data=err_data,
                            )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    return _spawn


@pytest.fixture(autouse=True)
def _fast_probe_queries(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    hook = _install_fast_samtools_header(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


# A seed takes about 26 ms on a Linux workstation and 1.7x that on CI Linux.
# CI's Windows and macOS runners take 2-5x CI Linux's time for samtools tests
# (measured for #2291), so they run fewer seeds to stay under 10 s. A local
# run of 10,000 seeds is recorded on #2291.
EXAMPLES = {"win32": 40, "darwin": 50}.get(sys.platform, 120)
_BOUNDS = ReferenceProbe()

_GRCH38 = {"chr1": 248956422, "chrY": 57227415, "chrM": 16569}
_GRCH37 = {"chr1": 249250621, "chrY": 59373566, "chrM": 16571}
_Y_MT = {"chrY": _GRCH38["chrY"], "chrM": _GRCH38["chrM"]}
# Each genome's contigs and the M5 (one letter, repeated) of their sequences.
_GENOMES = {
    "grch38": (_GRCH38, "a"),
    "grch38-other-m5": (_GRCH38, "b"),  # the same SN/LN dictionary
    "grch37": (_GRCH37, "c"),
    "y-mt": (_Y_MT, "a"),
}
# Each input's genome and any MD5 override a header carries.
_INPUTS = {
    "grch38": ("grch38", ""),
    "grch38-md5-grch37": ("grch38", f"@CO\tMD5:{sequence_signature(_GRCH37)}"),
    "y-mt": ("y-mt", ""),
    "y-mt-md5-grch38": (
        "y-mt",
        f"@RG\tID:a\tSM:s\tDS:MD5:{sequence_signature(_GRCH38)}",
    ),
    "grch37": ("grch37", ""),
}
# Each VCF's genome, its ##contig lines and its records. Without chr1's length
# its header names no build, so the worker reads the records for one.
_VCFS = {
    "vcf-grch38": ("grch38", _GRCH38, [("chr1", 1000)]),
    "vcf-y-mt": ("y-mt", _Y_MT, [("chrY", 2781480)]),
    "vcf-records-grch37": ("grch37", {}, [("chr1", 249000000)]),
}
_NAMES = ("hs38.fa.gz", "hg19.fa.gz", "a_grch38.fa", "b.fa.gz", "c_hg19.fna", "d.fasta")
_DESCRIPTIONS = {"grch38": "GRCh38", "grch38-other-m5": "", "grch37": "GRCh37"}


@dataclass
class _Fasta:
    path: Path
    genome: str
    fai: str  # local, missing, online or oversized
    dictionary: str  # the same states, for the .dict
    online: bool


@dataclass
class _Layout:
    seed: int
    input: str
    ref_mode: str  # library, fasta, configured or unconfigured
    fastas: list[_Fasta]
    crowded: Path | None
    offline: set[tuple[int, int]]
    forbidden: set[Path]

    @property
    def bounded(self) -> bool:
        return self.crowded is not None or any(
            "oversized" in (fasta.fai, fasta.dictionary) for fasta in self.fastas
        )

    @property
    def buildless_vcf(self) -> bool:
        return self.input in _VCFS and "chr1" not in _VCFS[self.input][1]

    def spec(self, path: Path | str | None) -> _Fasta | None:
        return next((f for f in self.fastas if str(f.path) == str(path)), None)

    def decodes(self, path: Path | str | None) -> bool:
        """Whether the local metadata of FASTA ``path`` shows the input decodes
        with it: every input contig's length, and its M5 if a .dict has one."""
        fasta = self.spec(path)
        if fasta is None or "local" not in (fasta.fai, fasta.dictionary):
            return False
        contigs, m5 = _GENOMES[fasta.genome]
        wanted, wanted_m5 = _GENOMES[_INPUTS[self.input][0]]
        return all(contigs.get(name) == length for name, length in wanted.items()) and (
            fasta.dictionary != "local" or m5 == wanted_m5
        )

    def describe(self) -> str:
        rows = [f"seed={self.seed} input={self.input} ref={self.ref_mode}"]
        rows += [
            f"  {f.path.parent.name}/{f.path.name}: {f.genome} fai={f.fai} "
            f"dict={f.dictionary} online={f.online}"
            for f in self.fastas
        ]
        if self.crowded:
            rows.append(f"  crowded: {self.crowded.name}")
        return "\n".join(rows)


def _write_index(path: Path, text: str, state: str, layout: _Layout) -> None:
    if state == "missing":
        return
    path.write_text(text, encoding="utf-8")
    if state == "oversized":
        # Valid lines, then a NUL tail no index parser reads as a contig.
        os.truncate(path, MAX_INDEX_BYTES + 1)
        layout.forbidden.add(path)
    elif state == "online":
        layout.offline.add((path.stat().st_dev, path.stat().st_ino))
        layout.forbidden.add(path)


def _make_layout(
    seed: int, root: Path, samples: dict[str, tuple[Path, str]]
) -> tuple[_Layout, Path]:
    rng = random.Random(seed)
    library = root / "share" / "reference"
    library.mkdir(parents=True)
    genomes = Path(reference_genomes_dir(library))
    genomes.mkdir(parents=True, exist_ok=True)
    inputs = root / "in"
    inputs.mkdir()
    input_name = rng.choice(list(_VCFS if rng.random() < 0.25 else _INPUTS))
    template = samples[input_name][0]
    sample = inputs / f"sample{template.suffix}"
    shutil.copyfile(template, sample)
    folders = [library, genomes, inputs]
    modes = ["library", "fasta", "configured", "unconfigured"]
    layout = _Layout(
        seed, input_name, rng.choices(modes, [5, 2, 2, 1])[0], [], None, set(), set()
    )
    states = ["local", "missing", "online", "oversized"]
    for name in rng.sample(_NAMES, rng.randint(0, 5)):
        layout.fastas.append(
            _Fasta(
                rng.choices(folders, [2, 4, 2])[0] / name,
                rng.choice(list(_GENOMES)),
                rng.choices(states, [7, 1, 2, 1])[0],
                rng.choices(states, [5, 3, 2, 1])[0],
                rng.random() < 0.15,
            )
        )
    if layout.ref_mode == "fasta" and not layout.fastas:
        layout.ref_mode = "library"
    if rng.random() < 0.15:
        # A folder holding a FASTA, which a truncated listing could hide:
        # exactly at the bound, one past it, or far past it, listed before
        # the FASTAs where a folder lists in creation order.
        folder = rng.choice([f.path.parent for f in layout.fastas] or folders)
        total = rng.choice([0, 1, _BOUNDS.max_entries]) + _BOUNDS.max_entries
        planned = len(list(folder.iterdir())) + sum(
            1 + (f.fai != "missing") + (f.dictionary != "missing")
            for f in layout.fastas
            if f.path.parent == folder
        )
        for index in range(total - planned):
            (folder / f"f{index:03d}.txt").touch()
        if total > _BOUNDS.max_entries:
            layout.crowded = folder
    for fasta in layout.fastas:
        contigs, m5 = _GENOMES[fasta.genome]
        _write_index(
            Path(f"{fasta.path}.fai"),
            "".join(f"{n}\t{ln}\t6\t60\t61\n" for n, ln in contigs.items()),
            fasta.fai,
            layout,
        )
        _write_index(
            Path(reference_dict_path(fasta.path)),
            "@HD\tVN:1.0\n"
            + "".join(
                f"@SQ\tSN:{n}\tLN:{ln}\tM5:{m5 * 32}\n" for n, ln in contigs.items()
            ),
            fasta.dictionary,
            layout,
        )
        # After its indexes: a folder one entry past the bound then lists it
        # last, where a folder lists in creation order.
        description = _DESCRIPTIONS.get(fasta.genome, "") if rng.random() < 0.5 else ""
        fasta.path.write_text(f">chr1 {description}\nACGT\n", encoding="utf-8")
        if fasta.online:
            info = fasta.path.stat()
            layout.offline.add((info.st_dev, info.st_ino))
            layout.forbidden.add(fasta.path)
    return layout, sample


@contextmanager
def _preflight_bounds(forbidden: set[Path], *, listing: bool = True) -> Iterator[None]:
    """Fail on opening an online-only or oversized file, or (with
    ``listing``) on listing more of a folder than the probe's bound."""
    real_open, real_scandir = builtins.open, os.scandir

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, (str, os.PathLike)) and Path(file) in forbidden:
            raise AssertionError(f"preflight opened {file}")
        return real_open(file, *args, **kwargs)

    @contextmanager
    def bounded_scandir(path: Any = ".") -> Iterator[Iterator[os.DirEntry[str]]]:
        with real_scandir(path) as listing:

            def entries() -> Iterator[os.DirEntry[str]]:
                for count, entry in enumerate(listing, 1):
                    if count > _BOUNDS.max_entries + 1:
                        raise AssertionError(f"preflight listed all of {path}")
                    yield entry

            yield entries()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(builtins, "open", guarded_open)
        patch.setattr(io, "open", guarded_open)
        if listing:
            patch.setattr(os, "scandir", bounded_scandir)
        yield


def _disagreements(
    seeds: Iterable[int], tmp_path: Path, samples: dict[str, tuple[Path, str]]
) -> list[str]:
    found: list[str] = []
    for seed in seeds:
        root = tmp_path / f"seed-{seed}"
        with pytest.MonkeyPatch.context() as patch:
            # The generated library is also the built-in default library.
            patch.setattr(
                runtime, "shared_data_root", lambda share=root / "share": share
            )
            layout, sample = _make_layout(seed, root, samples)
            patch.setattr(core_paths, "sys", SimpleNamespace(platform="win32"))
            patch.setattr(
                core_paths,
                "is_cloud_offline",
                lambda info, offline=layout.offline: (
                    stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) in offline
                ),
            )
            library = root / "share" / "reference"
            if layout.ref_mode == "unconfigured":
                patch.delitem(config.settings, "reference_library", raising=False)
            else:
                patch.setitem(config.settings, "reference_library", str(library))
            ref = {
                "library": library,
                "fasta": layout.fastas[0].path if layout.fastas else None,
            }.get(layout.ref_mode)
            header = samples[layout.input][1]
            problems = (
                _vcf_problems(layout, root, sample, header, ref)
                if is_vcf_path(sample)
                else _seed_problems(layout, root, sample, header, ref)
            )
        if problems:
            found.append(layout.describe() + "\n  " + "\n  ".join(problems))
        shutil.rmtree(root)
    return found


def _shared_problems(
    layout: _Layout, generic: ProbedReference, worker: str | None
) -> list[str]:
    """Preflight's generic probe against a worker's ``ReferenceLibrary``."""
    problems = []
    # A buildless VCF's records may swap the FASTA preflight guessed and flagged.
    if str(generic.fasta or "") != (worker or "") and not (
        generic.unconfirmed or generic.needs_records
    ):
        problems.append(f"preflight {generic.fasta}, worker {worker}")
    if (selected := layout.spec(generic.fasta)) and "oversized" in (
        selected.fai,
        selected.dictionary,
    ):
        problems.append(f"preflight confirmed {generic.fasta} past a bound")
    return problems


def _admission_problems(
    layout: _Layout,
    root: Path,
    sample: Path,
    ref: Path | None,
    operation: str,
    fastas: Iterable[str | None],
) -> list[str]:
    """Job admission names every online-only file of the workers' FASTAs, or
    refuses the job as unconfirmed; it may list every folder, as before."""
    touched = {
        path
        for fasta in fastas
        if fasta
        for path in (
            Path(fasta),
            Path(f"{fasta}.fai"),
            Path(reference_dict_path(fasta)),
        )
        if is_cloud_offline_path(path)
    }
    if not touched:
        return []
    op = operations()[operation]
    values = {
        "input": str(sample),
        **({"to": "cram"} if operation == "reads/convert" else {}),
        **({"ref": str(ref)} if ref else {}),
    }
    params = with_config_defaults(params_from_json(op, values))
    with _preflight_bounds(layout.forbidden, listing=False):
        admission = online_only_input_entries(
            operation, params, values, PathGuard([root])
        )
    undisclosed = touched - {path for _, path in admission.entries}
    if undisclosed and not admission.unconfirmed_references:
        return [f"admission disclosed none of {sorted(map(str, undisclosed))}"]
    return []


def _vcf_problems(
    layout: _Layout, root: Path, vcf: Path, header: str, ref: Path | None
) -> list[str]:
    """lineage/y's worker passes no signature for a VCF; microarray's does."""
    guard = PathGuard([root])
    with _preflight_bounds(layout.forbidden):
        lineage = local_reference(
            ref, vcf, header, guard, operation="lineage/y", alignment=False
        )
        microarray = local_reference(
            ref, vcf, header, guard, operation="microarray/make", alignment=False
        )
    lineage_worker = resolve_y_lineage_reference(vcf, ref).fasta
    microarray_worker = ReferenceLibrary(
        str(ref) if ref else None, calculate_bam_md5(vcf, None), input_path=vcf
    ).fasta
    problems = [
        *_shared_problems(layout, lineage, lineage_worker),
        *_shared_problems(layout, microarray, microarray_worker),
        *_admission_problems(
            layout,
            root,
            vcf,
            ref,
            "microarray/make",
            (lineage_worker, microarray_worker),
        ),
    ]
    for generic in (lineage, microarray):
        needs_records = generic.unconfirmed == vcf and layout.buildless_vcf
        if generic.unconfirmed and not (layout.bounded or needs_records):
            problems.append(f"unconfirmed without a bound: {generic}")
        if generic.needs_records and not layout.buildless_vcf:
            problems.append(f"needs records with a build in the header: {generic}")
    return problems


def _run_info_problems(
    layout: _Layout, root: Path, bam: Path, header: str, ref: Path | None
) -> list[str]:
    """inspect and qc coverage (#2859): preflight and admission find the
    FASTA their worker, ``run_info_reference``, uses."""
    guard = PathGuard([root])
    resolved = run_info_reference(
        str(ref) if ref else None, calculate_bam_md5(bam, header=header), header
    )
    # run_info reads only a file; a --ref folder comes back when none matches.
    worker = resolved if resolved and Path(resolved).is_file() else None
    problems = []
    for operation in ("inspect", "qc/coverage"):
        with _preflight_bounds(layout.forbidden):
            probed = local_reference(ref, bam, header, guard, operation=operation)
        if str(probed.fasta or "") != (worker or "") and not (
            probed.unconfirmed or probed.needs_records
        ):
            problems.append(f"{operation} preflight {probed.fasta}, worker {worker}")
        problems += _admission_problems(layout, root, bam, ref, operation, (worker,))
    return problems


def _seed_problems(
    layout: _Layout, root: Path, bam: Path, header: str, ref: Path | None
) -> list[str]:
    guard = PathGuard([root])
    with _preflight_bounds(layout.forbidden):
        generic = local_reference(ref, bam, header, guard, operation="call/all")
        base = local_reference(ref, bam, header, guard, operation="reads/convert")
        y_mt = y_mt_reference(ref, header, guard, cram=True)
        cram = y_mt.cram_source(header)
    # The worker: a command's ReferenceLibrary, and base_args()'s -T FASTA
    # (or the explicit --ref it refuses).
    worker = ReferenceLibrary(
        ref, calculate_bam_md5(bam), input_path=bam, skip_full_search=True
    ).fasta
    try:
        source = base_args(
            bam,
            ref=ref,
            outdir=root / "out",
            threads=1,
            memory=None,
            budget_memory=False,
        ).ref
        source_error = None
    except WGSExtractError as error:
        source, source_error = str(ref), str(error)
    try:
        y_mt_source = base_args(
            bam,
            ref=ref,
            outdir=root / "out",
            threads=1,
            memory=None,
            budget_memory=False,
            y_mt_reference=True,
        ).ref
        y_mt_error = None
    except WGSExtractError as error:
        y_mt_source, y_mt_error = None, str(error)
    problems = [
        *_shared_problems(layout, generic, worker),
        *_admission_problems(layout, root, bam, ref, "reads/convert", (worker, source)),
        *_run_info_problems(layout, root, bam, header, ref),
    ]
    if layout.ref_mode == "unconfigured":
        # #2859: with no reference_library, every worker resolves from the
        # default library `ref get` installs into, as if it were configured.
        configured = ReferenceLibrary(
            root / "share" / "reference",
            calculate_bam_md5(bam),
            input_path=bam,
            skip_full_search=True,
        ).fasta
        if worker != configured:
            problems.append(f"unconfigured worker {worker}, configured {configured}")
    # base_args() drops a FASTA whose .fai contradicts the input; preflight
    # reports that FASTA's mismatch instead.
    lengths = sequence_lengths(header)
    dropped = source is None and any(
        base.lengths.get(name, length) != length for name, length in lengths.items()
    )
    if str(base.fasta or "") != (source or "") and not (base.unconfirmed or dropped):
        problems.append(f"base_args() preflight {base.fasta}, worker -T {source}")
    if (generic.unconfirmed or base.unconfirmed or cram.unconfirmed) and not (
        layout.bounded
    ):
        problems.append(f"unconfirmed without a bound: {generic} {base} {cram}")
    if y_mt.explicit and y_mt.clash and y_mt.reference.fasta:
        if y_mt_error != y_mt.clash.detail(y_mt.reference.fasta, bam):
            problems.append(f"Y/MT preflight found {y_mt.clash}, worker: {y_mt_error}")
    # A probe bound blocks preflight, not extraction. Compare execution with
    # the legacy worker everywhere, including when preflight is unconfirmed.
    if y_mt_error != source_error or (source_error is None and y_mt_source != source):
        problems.append(
            f"Y/MT worker: {y_mt_error or y_mt_source}; "
            f"legacy worker: {source_error or source}"
        )
    if cram.fasta is not None:
        if str(cram.fasta) != y_mt_source:
            problems.append(
                f"CRAM preflight {cram.fasta}, Y/MT worker -T {y_mt_source}"
            )
        if str(cram.fasta) != (source or ""):
            problems.append(f"CRAM preflight {cram.fasta}, worker -T {source}")
        elif layout.ref_mode != "fasta" and not layout.decodes(cram.fasta):
            problems.append(
                f"CRAM preflight confirmed {cram.fasta}, which can't decode"
            )
    elif cram.unconfirmed is None and layout.decodes(y_mt_source):
        problems.append(
            f"CRAM preflight confirmed none; Y/MT worker -T {y_mt_source} decodes"
        )
    return problems


def _samples(tmp_path: Path) -> dict[str, tuple[Path, str]]:
    """Each input's template file and the header preflight reads from it."""
    samples = {}
    for name, (genome, override) in _INPUTS.items():
        contigs, m5 = _GENOMES[genome]
        lines = [
            "@HD\tVN:1.6\tSO:coordinate",
            *(f"@SQ\tSN:{n}\tLN:{ln}\tM5:{m5 * 32}" for n, ln in contigs.items()),
            *([override] if override else []),
        ]
        bam_path = tmp_path / f"{name}.bam"
        if _pysam is not None:
            header = _pysam.AlignmentHeader.from_text("\n".join(lines) + "\n")
            with _pysam.AlignmentFile(str(bam_path), "wb", header=header):
                pass
            bam = bam_path
        else:
            bam = Path(sam_to_bam(lines, bam_path))
        samples[name] = (bam, get_bam_header(bam))
    for name, (_, contigs, records) in _VCFS.items():
        vcf = tmp_path / f"{name}.vcf"
        vcf.write_text(
            "##fileformat=VCFv4.2\n"
            + "".join(f"##contig=<ID={n},length={ln}>\n" for n, ln in contigs.items())
            + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            + "".join(f"{c}\t{pos}\t.\tG\tA\t.\tPASS\t.\n" for c, pos in records),
            encoding="utf-8",
        )
        probe = probe_vcf_header(vcf)
        assert probe is not None and probe.text
        samples[name] = (vcf, probe.text)
    return samples


@needs_tools("samtools", "bcftools")
def test_2291_preflight_and_execution_select_the_same_reference(
    tmp_path: Path,
) -> None:
    disagreements = _disagreements(range(EXAMPLES), tmp_path, _samples(tmp_path))
    assert not disagreements, "\n".join(disagreements)
