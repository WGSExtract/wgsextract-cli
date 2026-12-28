import csv
import logging
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.lineage import LineageMtParams
from wgsextract_cli.core.alignment.metadata import read_group_samples
from wgsextract_cli.core.command_messages.lineage import LOG_MESSAGES, SYSTEM_MESSAGES
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.dependency_checks import (
    log_dependency_info,
    verify_dependencies,
)
from wgsextract_cli.core.genotype_qc import MTDNA, warn_low_depth
from wgsextract_cli.core.haplogrep_trees import (
    TREE_IDS,
    available_tree_ids,
    ensure_tree,
    file_tree,
    reference_library_for,
    selected_tree_ids,
    write_config,
)
from wgsextract_cli.core.input_kinds import detect_input_kind
from wgsextract_cli.core.mt_closest_vcf import MtVcfSample
from wgsextract_cli.core.paths import absolute_path, java_local_path
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.raw.reader import is_consensus_fasta_path
from wgsextract_cli.core.ref_library.mitochondrial import (
    CHM13_CHRM,
    CHM13_CHRM_MD5,
    RCRS_MD5,
    RefMismatch,
    fasta_mito,
    header_md5,
    mito_origin,
    ref_mismatches,
)
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.results import (
    Scalar,
    current_result,
    human_output,
    warn,
)
from wgsextract_cli.core.temp_directory import move_file, scratch_parent
from wgsextract_cli.core.tool_catalog import JAVA_JAR
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    WGSExtractError,
    get_resource_threads,
    run_command,
    run_pipeline,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    get_bam_header,
    get_chr_name,
    is_vcf_path,
    verify_paths_exist,
)
from wgsextract_cli.core.working_copies import (
    working_alignment_slice,
    working_cram_reference,
)
from wgsextract_cli.policy import require_allowed_haplogrep_tree

from ._lineage import closest as closest_mitogenomes
from ._lineage import heteroplasmy
from ._lineage.cfasta_mt import cfasta_mt_vcf
from ._lineage.chm13 import (
    has_reference_calls,
    lift_heteroplasmies,
    map_to_rcrs,
    site_depths,
)
from ._lineage.ydna import (
    extract_vcf_chromosome,
    resolve_lineage_tool,
    tool_command,
)

HAPLOGREP_BANNER = re.compile(r"Haplogrep 3 (\d\S*)")
HAPLOCHECK_BANNER = re.compile(r"haplocheck (\d\S*)")
MUTSERVE_BANNER = re.compile(r"mtDNA Variant Detection v(\d\S*)")


def _jar_command(path: str, jar_name: str) -> list[str]:
    """How to run a Java tool. Bioconda's wrappers pass their own paths to java
    unquoted, so they fail whenever the install path has a space (the GUI's
    runtime lives in "Application Support"); run the jar beside them instead."""
    if Path(path).is_file():
        # Absolute: the tools run with a temporary working directory.
        parts = [str(absolute_path(path))]
    else:
        parts = _tool_command_parts(path)
    if len(parts) > 1:
        # A resolved command such as `java -jar .../haplogrep3.jar` runs as it is.
        return parts
    jar = parts[0]
    if not jar.lower().endswith(".jar"):
        resolved = shutil.which(jar) or jar
        sibling = Path(resolved).resolve().parent / jar_name
        if not sibling.is_file():
            return tool_command(jar)
        jar = str(sibling)
    verify_dependencies(["java"])
    return [*JAVA_JAR, java_local_path(jar)]


def _haplocheck_path(explicit: str | None) -> str:
    """haplocheck, which only --contamination needs: probed for, so the command
    doesn't publish it as needed on every run."""
    path = explicit or get_tool_path("haplocheck")
    if not path:
        raise MissingDependencyError(
            "--contamination needs haplocheck, which is not installed; install "
            "WGS Extract's bio-tools or pass --haplocheck-path."
        )
    if path == explicit:
        if Path(path).name == path:
            path = get_tool_path(path) or path
        if path == explicit:
            verify_paths_exist({"--haplocheck-path": path})
    return path


def _mutserve_command(haplocheck_cmd: list[str]) -> list[str]:
    """mutserve, the variant caller haplocheck's own workflow runs, ships
    beside haplocheck.jar (Bioconda's haplocheck package)."""
    for index, part in enumerate(haplocheck_cmd):
        if Path(part).name.lower() == "haplocheck.jar":
            mutserve = Path(part).with_name("mutserve.jar")
            if mutserve.is_file():
                return [*haplocheck_cmd[:index], java_local_path(mutserve)]
    raise MissingDependencyError(
        "haplocheck's mutserve.jar was not found beside haplocheck.jar; install "
        "the haplocheck package, or point --haplocheck-path at its haplocheck.jar."
    )


_REAL_RUN_COMMAND = run_command
_BANNER_VERSION_CACHE: dict[tuple[tuple[str, ...], str, tuple[object, ...]], str] = {}


def _banner_cache_key(
    cmd: list[str], pattern: re.Pattern[str]
) -> tuple[tuple[str, ...], str, tuple[object, ...]] | None:
    """Return a cache key only for directly fingerprintable ``java -jar`` calls.

    Opaque wrapper scripts or launchers can delegate to a target JAR whose
    contents change without modifying the wrapper's own stamp, so they must
    always be probed freshly.
    """
    if len(cmd) < 3 or "-jar" not in cmd:
        return None
    jar_index = cmd.index("-jar") + 1
    if jar_index >= len(cmd):
        return None
    jar_path = Path(cmd[jar_index])
    if jar_path.suffix.lower() != ".jar" or not jar_path.is_file():
        return None
    executable = Path(shutil.which(cmd[0]) or cmd[0])
    if executable.name.lower() not in {"java", "java.exe"} or not executable.is_file():
        return None
    resolved_exe = executable.resolve()
    resolved_jar = jar_path.resolve()
    stamps: tuple[object, ...] = (
        executable,
        file_stamp(executable),
        resolved_exe,
        file_stamp(resolved_exe),
        jar_path,
        file_stamp(jar_path),
        resolved_jar,
        file_stamp(resolved_jar),
    )
    return (tuple(cmd), pattern.pattern, stamps)


def _banner_version(cmd: list[str], pattern: re.Pattern[str], home: str) -> str | None:
    """The version a Java tool prints in its banner, before parsing arguments.
    A tool that can't start raises ToolLaunchError (a missing dependency)."""
    cache_key: tuple[tuple[str, ...], str, tuple[object, ...]] | None = None
    if run_command is _REAL_RUN_COMMAND and cmd:
        cache_key = _banner_cache_key(cmd, pattern)
        if cache_key is not None:
            cached = _BANNER_VERSION_CACHE.get(cache_key)
            if cached is not None:
                return cached
    probe = run_command(cmd, capture_output=True, check=False, cwd=home)
    match = pattern.search(f"{probe.stdout}\n{probe.stderr}")
    version = match.group(1) if match else None
    if version is not None and cache_key is not None:
        _BANNER_VERSION_CACHE[cache_key] = version
    return version


def _record_banner_version(
    cmd: list[str], tool: str, pattern: re.Pattern[str], home: str
) -> str | None:
    """Record the version of the command that runs, not of one found by name."""
    version = _banner_version([*cmd, "--version"], pattern, home)
    if version:
        current_result().record_tool_version(tool, version)
    else:
        current_result().record_tool_command([tool])
    return version


def _require_one_sample(header: str) -> None:
    """haplocheck pools an alignment's reads, so they must be one sample's."""
    samples = read_group_samples(header)
    if len(samples) > 1:
        raise WGSExtractError(
            "--contamination needs a single-sample alignment; this one has read "
            f"groups of {len(samples)} samples ({', '.join(sorted(samples))})."
        )


def run_mt_haplogroup(params: LineageMtParams, *, tree_links: bool = False) -> None:
    """``lineage mt``; ``tree_links`` prints a tree link (CLI only)."""
    input_file = str(params.input)
    outdir_arg = str(params.outdir) if params.outdir else None
    verify_paths_exist({"--input": input_file})
    input_lower = input_file.lower()
    is_alignment = input_lower.endswith((".bam", ".cram"))
    is_cfasta = is_consensus_fasta_path(input_file)
    is_vcf = is_vcf_path(input_file, bcf=False)
    is_microarray = (
        not is_alignment
        and not is_cfasta
        and not is_vcf
        and detect_input_kind(input_file) == "microarray"
    )
    if not is_alignment and not is_cfasta and not is_vcf and not is_microarray:
        hint = (
            " A plain FASTA has the reference's bases where the sample has no "
            "call; use `consensus hfasta --target mt`, which marks them N."
            if input_lower.removesuffix(".gz").endswith((".fasta", ".fa", ".fna"))
            else ""
        )
        raise WGSExtractError(
            f"--input must be a BAM, CRAM, VCF, cFASTA, hFASTA, or microarray RAW file.{hint}"
        )
    if (is_alignment or is_cfasta or is_microarray) and params.sample is not None:
        raise WGSExtractError("--sample requires VCF input.")
    if is_microarray and params.contamination:
        raise WGSExtractError(
            "--contamination needs heteroplasmy levels (FORMAT/AF) from a BAM, CRAM, "
            "or heteroplasmy VCF; a microarray RAW file does not store allele fractions."
        )
    if is_microarray and params.closest is not None:
        raise WGSExtractError(
            "--closest requires at least 95% of rCRS positions to be callable; "
            "microarray RAW files probe only a small fraction of mtDNA sites."
        )
    if params.closest is not None and is_alignment and not params.contamination:
        raise WGSExtractError(
            "--closest needs --contamination on a BAM or CRAM: it ranks from "
            "mutserve's calls and per-position read depths."
        )
    if is_cfasta and params.contamination:
        raise WGSExtractError(
            "--contamination needs heteroplasmy levels (FORMAT/AF) from a BAM, CRAM, "
            "or heteroplasmy VCF; a consensus FASTA does not store allele fractions."
        )
    # CLI/API exclusive="tree" already rejects passing both --tree and
    # --tree-file explicitly; when --tree-file is given, let it override a
    # config.toml haplogrep_tree default (mirroring lineage y).
    custom_file_tree = (
        file_tree(params.tree_file) if params.tree_file is not None else None
    )
    tree_ids: list[str] = []
    if custom_file_tree is None:
        tree_ids = selected_tree_ids(params.tree)
        known_ids = available_tree_ids()
        for tid in tree_ids:
            if tid not in known_ids:
                raise WGSExtractError(
                    f"Unknown Haplogrep tree {tid!r}; choose one of {', '.join(known_ids)}, "
                    f"or add a [mt_trees.{tid}] table in config.toml."
                )
            if tid in TREE_IDS:
                require_allowed_haplogrep_tree(tid)

    logging.info("Running mtDNA haplogroup analysis...")

    # Check dependencies only after cheap input validation so invalid invocations fail fast.
    haplogrep_path = resolve_lineage_tool(
        params.haplogrep_path, "haplogrep3", "--haplogrep-path"
    )
    tools = ["haplogrep3"]
    if not is_microarray:
        tools.append("bcftools")
    haplocheck_cmd: list[str] = []
    if params.contamination:
        haplocheck_cmd = _jar_command(
            _haplocheck_path(params.haplocheck_path), "haplocheck.jar"
        )
        tools.append("haplocheck")
    if is_alignment or is_cfasta:
        tools.append("samtools")
    if is_alignment or is_cfasta:
        verify_dependencies(["bcftools", "samtools"])
    elif not is_microarray:
        verify_dependencies(["bcftools"])
    log_dependency_info(tools)

    cmd = _jar_command(haplogrep_path, "haplogrep3.jar")

    outdir = outdir_arg or str(absolute_path(input_file).parent)
    Path(outdir).mkdir(parents=True, exist_ok=True)
    logging.debug(f"Input file: {str(absolute_path(input_file))}")
    logging.debug(f"Output directory: {str(absolute_path(outdir))}")
    out_file = str(Path(outdir, "haplogrep_results.txt"))

    reference = None
    mapped = False
    bases: dict[int, str] = {}
    contamination: dict[str, str] | None = None
    contamination_outputs: list[tuple[Path, str]] = []
    mutserve_calls: tuple[str, str, str, str | None, str | None] | None = None
    kept: dict[str, Any] = {}
    kept_outputs: list[tuple[Path, str]] = []
    closest: dict[str, object] = {}
    closest_outputs: list[tuple[Path, str]] = []
    closest_sample: tuple[MtVcfSample, str] | None = None
    microarray_details: dict[str, object] | None = None

    if is_microarray:
        from wgsextract_cli.commands.microarray.compare import _template_roots
        from wgsextract_cli.mtdna.microarray_calls import (
            MICROARRAY_LINEAGE_WARNING,
            read_microarray_mt,
        )

        ref_arg = str(params.ref) if params.ref else None
        mt_calls = read_microarray_mt(
            Path(input_file),
            build=params.build,
            template_roots=_template_roots(ref_arg),
        )
        microarray_details = mt_calls.record()
        warn("mt_microarray_limited_data", MICROARRAY_LINEAGE_WARNING)
    else:
        mt_calls = None

    with tempfile.TemporaryDirectory(
        prefix=".wgse_haplogrep_", dir=scratch_parent(outdir)
    ) as tmp:
        # Without a configuration here, Haplogrep loads the one beside its jar
        # and downloads that file's trees into the installation.
        write_config(None, Path(tmp))
        version = _banner_version(cmd, HAPLOGREP_BANNER, tmp)
        if version is None:
            raise WGSExtractError(
                f"{haplogrep_path} is not Haplogrep 3; mtDNA haplogroups need "
                "Haplogrep 3 (the haplogrep3 package)."
            )
        current_result().record_tool_version("haplogrep3", version)
        if haplocheck_cmd:
            _record_banner_version(haplocheck_cmd, "haplocheck", HAPLOCHECK_BANNER, tmp)
        temp_vcf = str(Path(tmp, "mtdna.vcf.gz"))
        if is_alignment:
            logging.info(
                "Input is alignment. Extracting mitochondrial variants first..."
            )
            lib = ReferenceLibrary(
                str(params.ref) if params.ref else None,
                calculate_bam_md5(input_file, None),
                input_path=input_file,
            )
            if not lib.fasta:
                from wgsextract_cli.core.ref_library.needs import (
                    missing_reference_error,
                )

                raise missing_reference_error(
                    "calling mitochondrial variants",
                    input_path=input_file,
                    ref=params.ref,
                )
            logging.debug(f"Resolved reference: {lib.fasta}")
            reference = lib.fasta
            current_result().set_reference(lib.fasta, lib.build)

            cram_opt = ["-T", lib.fasta] if input_lower.endswith(".cram") else []
            chr_m = get_chr_name(input_file, "MT", cram_opt)
            origin = _require_rcrs(input_file, chr_m, cram_opt, lib.fasta)
            mapped = origin == CHM13_CHRM
            if haplocheck_cmd:
                _require_one_sample(get_bam_header(input_file, cram_opt))
            warn_low_depth(
                str(params.input),
                {MTDNA},
                outdir=outdir_arg,
                ref=lib.fasta,
                min_depth=params.qc_min_depth,
            )
            # CHM13's chrM is mapped onto the rCRS, which needs calls at every
            # site: one matching CHM13 at 10208 carries 10208C against the rCRS.
            calls = str(Path(tmp, "chm13_sites.vcf.gz")) if mapped else temp_vcf
            slice_disk = [(tmp, 32 * 1024 * 1024), (outdir, 4 * 1024 * 1024)]
            with ExitStack() as copies:
                reads = working_alignment_slice(
                    copies,
                    input_file,
                    [chr_m],
                    reference=lib.fasta,
                    access="sampled",
                    scope_fraction=0.001,
                    disk=slice_disk,
                    indexed=True,
                )
                tool_ref = (
                    working_cram_reference(
                        copies,
                        reads,
                        lib.fasta,
                        access="sampled",
                        scope_fraction=0.001,
                        disk=slice_disk,
                    )
                    or lib.fasta
                )
                run_pipeline(
                    [
                        ["bcftools", "mpileup", "-Ou", "-r", chr_m, "-f", tool_ref]
                        + [reads],
                        ["bcftools", "call", "--ploidy", "1", "-m"]
                        + ([] if mapped else ["-v"])
                        + ["-Oz", "-o", calls],
                    ],
                    stdout=subprocess.DEVNULL,
                    description="Mitochondrial variant calling",
                )
                _restore_staged_vcf_sample(calls, reads, input_file, Path(tmp))
                if mapped:
                    bases = map_to_rcrs(calls, chr_m, temp_vcf)
                if haplocheck_cmd:
                    contamination_vcf, mutserve_version = _call_heteroplasmies(
                        haplocheck_cmd, params, reads, tool_ref, chr_m, Path(tmp)
                    )
                    mutserve_calls = (
                        contamination_vcf,
                        chr_m,
                        lib.fasta,
                        origin,
                        mutserve_version,
                    )
                    if mapped:
                        contamination_vcf = Path(
                            lift_heteroplasmies(
                                str(Path(tmp, contamination_vcf)),
                                bases,
                                site_depths(calls),
                                chr_m,
                                str(Path(tmp, "heteroplasmies.rcrs.vcf.gz")),
                            )
                        ).name
            input_file = temp_vcf
        elif is_cfasta:
            consensus = cfasta_mt_vcf(input_file, params.ref, Path(tmp), temp_vcf)
            input_file, mapped = consensus.variants, consensus.mapped
            if params.closest is not None:
                # Before Haplogrep: input the ranking can't use fails early.
                closest_sample = (
                    closest_mitogenomes.read_vcf_sample(
                        consensus.all_sites, consensus.origin, use_info=True
                    ),
                    "consensus FASTA",
                )
        elif is_microarray:
            assert mt_calls is not None
            hsd_path = Path(tmp, "mtdna.hsd")
            hsd_path.write_text(mt_calls.to_hsd(), encoding="utf-8", newline="\n")
            input_file = str(hsd_path)
        else:
            # Filter VCF to chrM to avoid Haplogrep errors on large VCFs
            from wgsextract_cli.core.vcf_samples import list_samples, vcf_sample_index

            names = list_samples(input_file)
            sample = names[vcf_sample_index(names, params.sample, path=input_file)]
            current_result().add_metrics(
                vcf_sample=sample, vcf_multisample=len(names) > 1
            )
            chr_m = extract_vcf_chromosome(input_file, "MT", temp_vcf, sample=sample)
            origin = _require_rcrs(temp_vcf, chr_m)
            mapped = origin == CHM13_CHRM
            input_file = temp_vcf
            if params.closest is not None:
                closest_sample = (
                    closest_mitogenomes.read_vcf_sample(
                        Path(temp_vcf), origin, use_info=len(names) == 1
                    ),
                    "VCF",
                )
            if mapped:
                if haplocheck_cmd:
                    raise WGSExtractError(
                        "--contamination can't use a VCF called on CHM13v2.0's "
                        "chrM: its heteroplasmy levels aren't mapped onto the "
                        "rCRS. Use the BAM or CRAM instead."
                    )
                input_file = str(Path(tmp, "mtdna.rcrs.vcf.gz"))
                map_to_rcrs(temp_vcf, chr_m, input_file)
            if haplocheck_cmd:
                _require_heteroplasmy_levels(temp_vcf)
                contamination_vcf = temp_vcf

        if custom_file_tree is not None:
            resolved_trees = [custom_file_tree]
        else:
            library = reference_library_for(params.ref)
            resolved_trees = [ensure_tree(tid, library) for tid in tree_ids]
        tree = resolved_trees[0]
        # Haplogrep 3 reads its configuration from its working directory.
        write_config(tree, Path(tmp))
        logging.info(LOG_MESSAGES["running_haplogrep"].format(input=input_file))
        from wgsextract_cli.core import online_only

        primary_out = Path(tmp, "haplogrep_results.txt")
        try:
            with online_only.reference_reads(*(p for _, p in tree.files)):
                run_command(
                    cmd
                    + ["classify", "--tree", tree.spec, "--extend-report"]
                    + ["--in", java_local_path(absolute_path(input_file))]
                    + ["--out", java_local_path(absolute_path(str(primary_out)))],
                    cwd=tmp,
                )
        except (OSError, subprocess.SubprocessError) as e:
            raise WGSExtractError(f"Haplogrep failed: {e}") from e
        primary_row = _haplogrep_row(primary_out, reference)

        extra_tree_calls: list[dict[str, Any]] = []
        for extra in resolved_trees[1:]:
            write_config(extra, Path(tmp))
            extra_out = str(Path(tmp, f"haplogrep_{extra.id}.txt"))
            try:
                with online_only.reference_reads(*(p for _, p in extra.files)):
                    run_command(
                        cmd
                        + ["classify", "--tree", extra.spec, "--extend-report"]
                        + ["--in", java_local_path(absolute_path(input_file))]
                        + ["--out", java_local_path(absolute_path(extra_out))],
                        cwd=tmp,
                    )
            except (OSError, subprocess.SubprocessError) as e:
                raise WGSExtractError(
                    f"Haplogrep failed for tree {extra.spec}: {e}"
                ) from e
            extra_rows = _read_tsv(extra_out, f"Haplogrep ({extra.id})")
            if extra_rows and (extra_rows[0].get("Haplogroup") or "").strip():
                extra_tree_calls.append(
                    {
                        "id": extra.id,
                        "name": extra.name,
                        "version": extra.version,
                        "haplogroup": extra_rows[0]["Haplogroup"].strip(),
                        "quality": (extra_rows[0].get("Quality") or "").strip(),
                    }
                )

        if haplocheck_cmd:
            contamination, contamination_outputs = _run_haplocheck(
                haplocheck_cmd, Path(contamination_vcf).name, Path(outdir), tmp
            )
        if mutserve_calls:
            calls, contig, fasta, called_on, mutserve_version = mutserve_calls
            kept, kept_outputs = heteroplasmy.keep(
                Path(tmp),
                calls,
                Path(outdir),
                origin=called_on,
                contig=contig,
                fasta=fasta,
                version=mutserve_version,
            )
            if params.closest is not None:
                closest, closest_outputs = closest_mitogenomes.rank(
                    kept_outputs,
                    called_on,
                    Path(outdir),
                    params.closest,
                    Path(reference_library_for(params.ref)),
                    int(get_resource_threads(params.threads)),
                )
        if params.closest is not None and closest_sample is not None:
            closest, closest_outputs = closest_mitogenomes.rank_vcf_sample(
                *closest_sample,
                Path(outdir),
                params.closest,
                Path(reference_library_for(params.ref)),
                int(get_resource_threads(params.threads)),
            )
        move_file(primary_out, out_file)

    _print_haplogrep_result(
        out_file,
        reference,
        tree_links,
        row=primary_row,
        details={
            "haplogrep_version": version,
            "tree": {"id": tree.id, "version": tree.version, "name": tree.name},
        }
        | ({"mt_reference": f"{CHM13_CHRM}, mapped onto the rCRS"} if mapped else {})
        | ({"heteroplasmy": kept} if kept else {})
        | ({"closest_mitogenomes": closest} if closest else {})
        | ({"microarray": microarray_details} if microarray_details else {}),
        contamination=contamination,
        extra_tree_calls=extra_tree_calls,
    )
    for path, role in [*contamination_outputs, *kept_outputs, *closest_outputs]:
        current_result().add_output(path, role)


cmd_mtdna = cli_handler(LineageMtParams, run_mt_haplogroup, tree_links="tree_links")


def _restore_staged_vcf_sample(
    vcf_path: str, staged_reads: str, archive_input: str, work_dir: Path
) -> None:
    """Restore archive-backed VCF sample identity when an alignment lacks @RG SM."""
    if staged_reads == archive_input:
        return
    from wgsextract_cli.core.vcf_samples import list_samples

    samples = list_samples(vcf_path)
    if len(samples) != 1 or samples[0] not in {
        staged_reads,
        str(absolute_path(staged_reads)),
    }:
        return
    sample_file = work_dir / "archive_sample.txt"
    sample_file.write_text(f"{archive_input}\n", encoding="utf-8", newline="\n")
    reheadered = str(work_dir / "reheadered_mt.vcf.gz")
    run_command(
        ["bcftools", "reheader", "-s", str(sample_file), "-o", reheadered, vcf_path]
    )
    os.replace(reheadered, vcf_path)


def _call_heteroplasmies(
    haplocheck_cmd: list[str],
    params: LineageMtParams,
    alignment: str,
    fasta: str,
    chr_m: str,
    tmp: Path,
) -> tuple[str, str | None]:
    """Call chrM homo- and heteroplasmies with mutserve, as haplocheck's own
    workflow does: bcftools calls have no heteroplasmy levels. Returns the
    calls' file name in ``tmp`` and mutserve's version."""
    mutserve = _mutserve_command(haplocheck_cmd)
    version = _record_banner_version(mutserve, "mutserve", MUTSERVE_BANNER, str(tmp))
    # mutserve names the sample after the BAM file, and haplocheck splits sample
    # names at "_maj"; a fixed name keeps user file names out of both.
    chrm_bam = "sample.bam"
    run_command(
        ["samtools", "view", "-b", "-T", fasta, "-o", str(tmp / chrm_bam)]
        + [alignment, chr_m]
    )
    run_command(["samtools", "index", str(tmp / chrm_bam)])
    with (tmp / "chrM.fasta").open("w", encoding="utf-8", newline="\n") as out:
        run_command(["samtools", "faidx", fasta, chr_m], stdout=out)
    threads = get_resource_threads(params.threads)
    calls = "heteroplasmies.vcf.gz"
    logging.info("Calling mtDNA heteroplasmies with mutserve...")
    current_result().record_tool_command(["mutserve"])
    try:
        # mutserve names its text report after the output path up to the
        # path's first dot, so every path it gets is relative to tmp.
        run_command(
            [*mutserve, "call", *heteroplasmy.mutserve_settings()]
            + ["--no-ansi", "--threads", str(threads)]
            + ["--contig-name", chr_m, "--reference", "chrM.fasta"]
            + ["--output", calls, chrm_bam],
            cwd=str(tmp),
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"mutserve failed: {e}") from e
    return calls, version


def _require_heteroplasmy_levels(vcf: str) -> None:
    header = run_command(["bcftools", "view", "-h", vcf], capture_output=True).stdout
    if "##FORMAT=<ID=AF," not in header:
        raise WGSExtractError(
            "--contamination needs heteroplasmy levels (FORMAT/AF), as mutserve or "
            "GATK Mutect2 write; this VCF has none. Use the BAM or CRAM instead."
        )


# haplocheck's report, its extended (--raw) table and its HTML report.
_HAPLOCHECK_OUTPUTS = (
    ("haplocheck_contamination.txt", "contamination_report"),
    ("haplocheck_contamination.raw.txt", "contamination_details"),
    ("haplocheck_contamination.html", "contamination_html"),
)


def _run_haplocheck(
    haplocheck_cmd: list[str], vcf: str, outdir: Path, tmp: str
) -> tuple[dict[str, str], list[tuple[Path, str]]]:
    """Run haplocheck on ``vcf`` (a file in ``tmp``); its first row and outputs."""
    logging.info("Checking mtDNA contamination with haplocheck...")
    report = _HAPLOCHECK_OUTPUTS[0][0]
    try:
        # Relative paths, as for mutserve: it derives the other outputs' names.
        run_command([*haplocheck_cmd, "--raw", "--out", report, vcf], cwd=tmp)
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"haplocheck failed: {e}") from e
    # Read this run's reports before publishing them: haplocheck can exit 0
    # without writing one, and outdir may hold an earlier run's.
    raw = Path(tmp, _HAPLOCHECK_OUTPUTS[1][0])
    rows = _read_tsv(raw, "haplocheck") if raw.is_file() else []
    rows = rows or _read_tsv(Path(tmp, report), "haplocheck")
    if not rows:
        raise WGSExtractError("haplocheck wrote no contamination result.")
    outputs = []
    for name, role in _HAPLOCHECK_OUTPUTS:
        if Path(tmp, name).is_file():
            target = outdir / name
            move_file(Path(tmp, name), target)
            outputs.append((target, role))
    if not any(role == "contamination_html" for _, role in outputs):
        # haplocheck 1.3.3 on Windows can't load its report template, but
        # still writes the tables and exits 0.
        warn(
            "haplocheck_no_html",
            "haplocheck wrote no HTML report; its text reports hold the result.",
        )
    return rows[0], outputs


def _read_tsv(path: str | Path, tool: str) -> list[dict[str, str]]:
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f, delimiter="\t"))
    except OSError as e:
        raise WGSExtractError(f"{tool} did not write {path}: {e}") from e


def _require_rcrs(
    path: str,
    chr_m: str,
    cram_opt: list[str] | None = None,
    fasta: str | None = None,
) -> str | None:
    """Refuse an mtDNA sequence that isn't the rCRS Haplogrep's positions
    assume, unless it is CHM13v2.0's chrM, which is mapped onto the rCRS;
    warn of one nothing confirms as the rCRS. Returns its origin: "rCRS",
    CHM13_CHRM or None (unconfirmed)."""
    problem, origin = _mito_check(path, chr_m, cram_opt, fasta)
    if problem:
        raise WGSExtractError(problem)
    if origin == CHM13_CHRM:
        logging.info(f"{chr_m} is {CHM13_CHRM}: mapping its calls onto the rCRS.")
        return origin
    if origin is None:
        warn(
            "mt_reference_unconfirmed",
            f"{chr_m} isn't confirmed as the rCRS whose positions Haplogrep "
            "classifies; check that it was called against an rCRS chrM (such "
            "as hg38's or hs37d5's), or the haplogroup may be wrong.",
        )
    return origin


def alignment_mito_problem(alignment: str, ref: str | None) -> str | None:
    """Why ``lineage mt`` would refuse this BAM/CRAM's chrM, or None
    (also when that can't be told here: the command reports it then)."""
    try:
        header = get_bam_header(alignment) or None
        lib = ReferenceLibrary(
            ref,
            calculate_bam_md5(alignment, None, header=header),
            input_path=alignment,
        )
        cram = alignment.lower().endswith(".cram")
        cram_opt = ["-T", lib.fasta] if cram and lib.fasta else []
        if header is None and cram_opt:
            header = get_bam_header(alignment, cram_opt) or None
        chr_m = get_chr_name(alignment, "MT", cram_opt, header=header)
        return _mito_check(alignment, chr_m, cram_opt, lib.fasta, header=header)[0]
    except (WGSExtractError, OSError, subprocess.SubprocessError):
        return None


def _format_ref_allele(allele: str, limit: int = 20) -> str:
    if len(allele) <= limit:
        return allele
    return f"{allele[:limit]}... ({len(allele)} bp)"


def _first_base_diff(observed: str, expected: str) -> int | None:
    for offset, (obs, exp) in enumerate(zip(observed, expected, strict=False)):
        if obs != exp:
            return offset
    return None


def _describe_ref_expected(
    mismatch: RefMismatch, ref_name: str, seq_len: int = 16569, limit: int = 20
) -> str:
    if mismatch.pos < 1:
        return f"before position 1 of {ref_name}"
    if not mismatch.expected:
        return f"past {seq_len} bp in {ref_name}"
    diff = _first_base_diff(mismatch.observed, mismatch.expected)
    if len(mismatch.expected) < len(mismatch.observed):
        if diff is not None and diff >= limit:
            return (
                f"first differs from {ref_name} at position {mismatch.pos + diff} "
                f"(REF {mismatch.observed[diff]} vs {ref_name} {mismatch.expected[diff]}) "
                f"and ends at {seq_len} bp"
            )
        return (
            f"{ref_name} ends at {seq_len} bp with "
            f"{_format_ref_allele(mismatch.expected, limit)}"
        )
    if len(mismatch.observed) > limit and diff is not None and diff >= limit:
        return (
            f"first differs from {ref_name} at position {mismatch.pos + diff} "
            f"(REF {mismatch.observed[diff]} vs {ref_name} {mismatch.expected[diff]})"
        )
    return f"{ref_name} has {_format_ref_allele(mismatch.expected, limit)}"


def _ref_mismatch_message(
    chr_m: str,
    rcrs_mismatch: RefMismatch,
    chm13_mismatch: RefMismatch,
    seq_len: int = 16569,
) -> str:
    if (
        rcrs_mismatch.pos == chm13_mismatch.pos
        and rcrs_mismatch.observed == chm13_mismatch.observed
    ):
        observed = _format_ref_allele(rcrs_mismatch.observed)
        if rcrs_mismatch.pos < 1:
            detail = (
                f"position {rcrs_mismatch.pos} has REF {observed} (before position 1)"
            )
        elif not rcrs_mismatch.expected and not chm13_mismatch.expected:
            detail = (
                f"position {rcrs_mismatch.pos} has REF {observed} "
                f"(past {seq_len} bp in both references)"
            )
        else:
            rcrs_desc = _describe_ref_expected(rcrs_mismatch, "rCRS", seq_len)
            chm13_desc = _describe_ref_expected(chm13_mismatch, CHM13_CHRM, seq_len)
            detail = (
                f"position {rcrs_mismatch.pos} has REF {observed} "
                f"({rcrs_desc}; {chm13_desc})"
            )
    else:
        rcrs_obs = _format_ref_allele(rcrs_mismatch.observed)
        chm13_obs = _format_ref_allele(chm13_mismatch.observed)
        rcrs_desc = _describe_ref_expected(rcrs_mismatch, "rCRS", seq_len)
        chm13_desc = _describe_ref_expected(chm13_mismatch, CHM13_CHRM, seq_len)
        detail = (
            f"position {rcrs_mismatch.pos} has REF {rcrs_obs} ({rcrs_desc}); "
            f"position {chm13_mismatch.pos} has REF {chm13_obs} ({chm13_desc})"
        )
    return (
        f"{chr_m} REF alleles match neither the rCRS nor {CHM13_CHRM}: "
        f"{detail}. Use a VCF called against a reference whose chrM is the "
        "rCRS (hg38, hs37d5, or CHM13v2.0's rCRS analysis set), or "
        "CHM13v2.0's own chrM."
    )


def _mito_check(
    path: str,
    chr_m: str,
    cram_opt: list[str] | None = None,
    fasta: str | None = None,
    *,
    header: str | None = None,
) -> tuple[str | None, str | None]:
    """Why Haplogrep can't use ``path``'s chrM (or None), and its origin:
    "rCRS", CHM13_CHRM (mapped onto the rCRS, #832), or None when nothing
    confirms either.

    Length alone can't tell (#827): CHM13v2.0's chrM is as long as the rCRS but
    rotated. A CHM13 MD5 in the header settles it; otherwise an alignment's
    reference or a VCF's REF alleles decide, ahead of an rCRS MD5. A VCF whose
    REF alleles match neither the rCRS nor CHM13v2.0's chrM is refused (#2757).
    """
    rows: list[list[str]] = []
    if is_vcf_path(path, bcf=False):
        query = ["bcftools", "query", "-f", "%CHROM\\t%POS\\t%REF\\n", path]
        out = run_command(query, capture_output=True).stdout
        rows = [line.split("\t") for line in out.splitlines() if line]
        names = sorted({row[0] for row in rows})
        if len(names) > 1:
            return f"{path} has mtDNA records on {', '.join(names)}; use one.", None
        # A plain VCF's chromosome name is a guess: its records have the real one.
        chr_m = names[0] if names else chr_m
    if not header:
        header = get_bam_header(path, cram_opt)
    length = sequence_lengths(header).get(chr_m)
    if length is not None and length != 16569:
        if length == 16571:
            return SYSTEM_MESSAGES["YorubaWarning"], None
        return (
            f"{chr_m} is {length} bp, not the 16569 bp rCRS that Haplogrep's "
            "positions refer to.",
            None,
        )
    md5 = header_md5(header, chr_m)
    origin = {CHM13_CHRM_MD5: CHM13_CHRM, RCRS_MD5: "rCRS"}.get(md5 or "")
    if fasta:
        # The reference variants are called against outranks the header.
        sequence = fasta_mito(fasta, chr_m)
        called_on = mito_origin(sequence) if sequence else None
        # Either way round, reads aligned to one chrM would be called against
        # the other's positions.
        if origin and origin != called_on and (called_on or origin == CHM13_CHRM):
            actual = f"is {called_on}" if called_on else "isn't"
            return (
                f"{chr_m} is {origin} in the alignment's header, but the "
                f"reference's ({fasta}) {actual}. Pass the reference it was "
                "aligned to with --ref.",
                None,
            )
        origin = called_on or origin
    elif rows:
        rcrs_mismatch, chm13_mismatch = ref_mismatches(
            (int(row[1]), row[2]) for row in rows
        )
        if rcrs_mismatch is not None and chm13_mismatch is not None:
            return _ref_mismatch_message(chr_m, rcrs_mismatch, chm13_mismatch), None
        if origin != CHM13_CHRM and (rcrs_mismatch is None) != (chm13_mismatch is None):
            # The VCF's REFs outrank an rCRS md5 its header may carry over;
            # REFs both references share prove nothing.
            origin = "rCRS" if rcrs_mismatch is None else CHM13_CHRM
    if origin in (None, "rCRS"):
        return None, origin
    if origin == CHM13_CHRM and (fasta or not rows or has_reference_calls(path)):
        return None, origin
    if origin == CHM13_CHRM:
        return (
            f"{chr_m} is {CHM13_CHRM}, whose positions aren't the rCRS's that "
            "Haplogrep classifies. This VCF has variants only or lacks a complete "
            "call at CHM13 position 9631. Mapping needs calls at every site: a "
            "sample matching CHM13 there carries 10208C against the rCRS. "
            "Use the BAM or CRAM, or a VCF called at all sites (`bcftools "
            "call -m` without `-v`, or a gVCF).",
            origin,
        )
    return (
        f"{chr_m} is {origin}, not the rCRS: its positions aren't the ones "
        "Haplogrep classifies, so the haplogroup would be wrong. Use an "
        "alignment or VCF made against a reference whose chrM is the rCRS "
        "(hg38, hs37d5, or CHM13v2.0's rCRS analysis set), or CHM13v2.0's own "
        "chrM; `wgsextract reads realign` re-maps a BAM or CRAM.",
        origin,
    )


def _scalar(value: str | None) -> Scalar:
    try:
        return float(value) if value else None
    except ValueError:
        return value


# Haplogrep's extended-report columns, too long for the console summary.
_LONG_COLUMNS = {
    "Not_Found_Polys",
    "Found_Polys",
    "Remaining_Polys",
    "AAC_In_Remainings",
    "Input_Sample",
}


def _haplogrep_row(out_file: str | Path, reference: str | None) -> dict[str, str]:
    rows = _read_tsv(out_file, "Haplogrep")
    # Haplogrep writes a header alone when the input has no mtDNA variants, as
    # when the alignment was called against a reference of another build.
    if not rows or not (rows[0].get("Haplogroup") or "").strip():
        hint = (
            f"Check that the reference used ({reference}) is the one the input "
            "was aligned to; pass it with --ref."
            if reference
            else "Check that the VCF has mtDNA (chrM/MT) variant calls."
        )
        raise WGSExtractError(
            f"Haplogrep could not predict an mtDNA haplogroup: it found no "
            f"mtDNA variants. {hint}"
        )
    return rows[0]


def _print_haplogrep_result(
    out_file: str,
    reference: str | None,
    tree_links: bool = False,
    *,
    row: dict[str, str] | None = None,
    details: dict[str, Any] | None = None,
    contamination: dict[str, str] | None = None,
    extra_tree_calls: list[dict[str, Any]] | None = None,
) -> None:
    if row is None:
        row = _haplogrep_row(out_file, reference)
    result = current_result()
    result.add_output(out_file, "haplogroup_report")
    primary_tree = (details or {}).get("tree") or {}
    tree_calls: list[dict[str, Any]] = []
    if primary_tree:
        tree_calls.append(
            {
                "id": primary_tree.get("id", ""),
                "name": primary_tree.get("name", ""),
                "version": primary_tree.get("version", ""),
                "haplogroup": row["Haplogroup"].strip(),
                "quality": (row.get("Quality") or "").strip(),
            }
        )
    if extra_tree_calls:
        tree_calls.extend(extra_tree_calls)
    result.set_details(
        {"haplogrep": row, **(details or {})}
        | ({"tree_calls": tree_calls} if tree_calls else {})
        | ({"haplocheck": contamination} if contamination else {})
    )
    result.add_metrics(
        haplogroup=row["Haplogroup"].strip(),
        haplogroup_quality=_scalar(row.get("Quality")),
    )
    human_output("\n🧬 Haplogrep Lineage Result:")
    human_output("-" * 30)
    for header, value in row.items():
        if header and value and header not in _LONG_COLUMNS:
            human_output(f"{header:<15} : {value}")
    tree = (details or {}).get("tree")
    if tree:
        human_output(f"{'Tree':<15} : {tree['name']} ({tree['id']}@{tree['version']})")
    if extra_tree_calls:
        human_output("Additional tree calls:")
        for entry in extra_tree_calls:
            qual = f" [Quality {entry['quality']}]" if entry.get("quality") else ""
            human_output(f"  {entry['name']}: {entry['haplogroup']}{qual}")
    if contamination:
        _report_contamination(contamination)
    if tree_links:
        from ._lineage.links import print_tree_links

        primary_tree_id = (
            str(tree["id"]) if isinstance(tree, dict) and tree.get("id") else None
        )
        print_tree_links(row["Haplogroup"], mitochondrial=True, tree_id=primary_tree_id)
    human_output("-" * 30 + "\n")


def _report_contamination(row: dict[str, str]) -> None:
    status = (row.get("Contamination Status") or "").strip()
    # Java formats it in the default locale: 0,021 in comma-decimal ones.
    level = (row.get("Contamination Level") or "").strip().replace(",", ".")
    result = current_result()
    result.add_metrics(
        mt_contamination=status or None,
        mt_contamination_level=_scalar(level if level != "ND" else None),
    )
    shown = status + (f" (level {level})" if level and level != "ND" else "")
    human_output(f"{'Contamination':<15} : {shown or 'unknown'} (haplocheck)")
    if status == "YES":
        warn(
            "mt_contamination",
            f"haplocheck found mtDNA contamination (level {level}): a second "
            f"haplogroup, {row.get('Minor Haplogroup') or 'unknown'}, is mixed in "
            f"with {row.get('Major Haplogroup') or 'the major one'}. The "
            "haplogroup call may be unreliable.",
            level=_scalar(level),
            major_haplogroup=row.get("Major Haplogroup"),
            minor_haplogroup=row.get("Minor Haplogroup"),
        )
