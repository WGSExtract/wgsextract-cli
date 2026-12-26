"""``vcf merge``, and the merge ``call all --merge`` makes: one sample's VCFs
from different callers or variant types joined into one, sorted by position."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from wgsextract_cli.api.vcf_specs.files import VcfMergeParams
from wgsextract_cli.commands.vcf.inputs import require_vcf_input, vcf_input_handler
from wgsextract_cli.core._header_parsing import sequence_lengths
from wgsextract_cli.core.atomic_output import safe_output
from wgsextract_cli.core.chromosomes import accession_chromosome, strip_chr_prefix
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.output_location import single_output_path
from wgsextract_cli.core.paths import absolute_path, same_path
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.core.variant_files import (
    ensure_vcf_indexed,
    vcf_header_chromosomes,
    verify_paths_exist,
)
from wgsextract_cli.core.variant_sample import indexed_vcf_copy
from wgsextract_cli.core.vcf_samples import list_samples, vcf_sample_index

_BGZF_SUFFIXES = (".vcf.gz", ".vcf.bgz")
_SAMPLE_WHITESPACE = " \t\n\r\v\f"


def _reheader_sample(name: str) -> str:
    return "".join(f"\\{c}" if c in _SAMPLE_WHITESPACE + "\\" else c for c in name)


_DELLY_RDCN_INT_HEADER = "##FORMAT=<ID=RDCN,Number=1,Type=Integer,"
_DELLY_RDCN_FLOAT_HEADER = "##FORMAT=<ID=RDCN,Number=1,Type=Float,"


def _fix_delly_rdcn_header(vcf: str, work: str, index: int) -> str:
    """Repair Delly's ``FORMAT/RDCN`` header when declared ``Type=Integer``
    even though records carry floating-point copy-number values (e.g. ``1.98``)."""
    header = run_command(
        ["bcftools", "view", "-h", "--no-version", vcf], capture_output=True
    ).stdout
    if _DELLY_RDCN_INT_HEADER not in header:
        return vcf
    fixed_hdr = Path(work, f"part{index}.rdcn.hdr")
    fixed_hdr.write_text(
        header.replace(_DELLY_RDCN_INT_HEADER, _DELLY_RDCN_FLOAT_HEADER),
        encoding="utf-8",
        newline="\n",
    )
    fixed_vcf = str(Path(work, f"part{index}.rdcn.vcf.gz"))
    run_command(["bcftools", "reheader", "-h", str(fixed_hdr), "-o", fixed_vcf, vcf])
    ensure_vcf_indexed(fixed_vcf)
    return fixed_vcf


def merge_vcfs(
    vcfs: list[str], out_vcf: str, *, selected: str | None = None
) -> list[tuple[str, str]]:
    """Join single-sample VCFs into one, sorted by position, and index it.
    A part whose sample is named differently (Sniffles names it after the
    file) is renamed to the first part's sample; returns each renamed part
    with the name it had."""
    verify_dependencies(["bcftools", "tabix"])
    inputs = []
    for vcf in vcfs:
        names = list_samples(vcf)
        multi = len(names) > 1
        name = names[vcf_sample_index(names, selected if multi else None, path=vcf)]
        inputs.append((vcf, name, multi))
    if (
        any(multi for _, _, multi in inputs)
        and len({name for _, name, _ in inputs}) > 1
    ):
        bindings = ", ".join(f"{vcf}: {name!r}" for vcf, name, _ in inputs)
        raise UsageError(
            "The resolved sample must have the same name across inputs when "
            f"merging multi-sample VCFs ({bindings})."
        )
    sample = None
    renamed: list[tuple[str, str]] = []
    with tempfile.TemporaryDirectory(dir=Path(out_vcf).parent) as work:
        parts: list[str] = []
        for index, (vcf, name, multi) in enumerate(inputs):
            original = vcf
            vcf = _fix_delly_rdcn_header(vcf, work, index)
            if multi:
                subset = Path(work, f"sample{index}")
                subset.mkdir()
                vcf = indexed_vcf_copy(vcf, subset, name, clean_cohort_info=True)
            if sample is None:
                sample = name
            elif name != sample:
                renamed.append((original, name))
                part = str(Path(work, f"part{index}.vcf.gz"))
                samples_file = Path(work, f"part{index}.samples")
                rename = sample
                if any(c in _SAMPLE_WHITESPACE for c in sample):
                    # A bare name with spaces looks like an old/new pair.
                    # In pair mode reheader trims the last header field.
                    old = name.rstrip(_SAMPLE_WHITESPACE)
                    rename = f"{_reheader_sample(old)}\t{_reheader_sample(sample)}"
                samples_file.write_text(rename + "\n", encoding="utf-8", newline="\n")
                run_command(
                    ["bcftools", "reheader", "-s", str(samples_file)]
                    + ["-o", part, vcf]
                )
                ensure_vcf_indexed(part)
                vcf = part
            parts.append(vcf)
        with safe_output(out_vcf) as staged:
            if len(parts) == 1:
                run_command(["bcftools", "view", "-Oz", "-o", staged, parts[0]])
            else:
                # contract: --allow-overlaps interleaves the parts by position,
                # keeping every record, so the merge is coordinate-sorted.
                run_command(
                    ["bcftools", "concat", "--allow-overlaps", "--no-version"]
                    + ["-Oz", "-o", staged, *parts]
                )
    ensure_vcf_indexed(out_vcf)
    return renamed


def _header(vcf: str) -> str:
    return run_command(
        ["bcftools", "view", "-h", "--no-version", vcf], capture_output=True
    ).stdout


def _contig_key(contig: str) -> str:
    """(AI): One name for a chromosome however a build spells it, so ``1`` and
    ``chr1`` (or ``MT`` and ``chrM``) are compared as the same contig."""
    name = strip_chr_prefix(contig, ignore_case=True).lower()
    return "m" if name == "mt" else name


def _refuse_mixed_builds(vcfs: list[str]) -> None:
    """Refuse VCFs whose headers give one chromosome different lengths, under
    any spelling of its name: they were called on different reference builds,
    so their positions don't agree. Refuse one chromosome named two ways too
    (``1`` and ``chr1``): the merge would hold it as two contigs."""
    seen: dict[str, tuple[str, int, str]] = {}
    declared: dict[str, dict[str, str]] = {}
    for vcf in vcfs:
        header = _header(vcf)
        for contig in vcf_header_chromosomes(header):
            declared.setdefault(_contig_key(contig), {}).setdefault(contig, vcf)
        for contig, length in sequence_lengths(header).items():
            name, first_length, first_vcf = seen.setdefault(
                _contig_key(contig), (contig, length, vcf)
            )
            if first_length != length:
                raise UsageError(
                    f"{Path(vcf).name} and {Path(first_vcf).name} were called on "
                    f"different reference builds: their {contig} and {name} are "
                    f"{length:,} and {first_length:,} bp long."
                )
            if name != contig:
                raise _named_two_ways(name, first_vcf, contig, vcf)
    # An accession and an ordinary name, though the latter has no length.
    for names in declared.values():
        if len(names) > 1 and any(map(accession_chromosome, names)):
            (name, first_vcf), (contig, vcf), *_ = names.items()
            raise _named_two_ways(name, first_vcf, contig, vcf)


def _named_two_ways(name: str, first_vcf: str, contig: str, vcf: str) -> UsageError:
    return UsageError(
        f"{Path(vcf).name} names {name} {contig!r} and "
        f"{Path(first_vcf).name} names it {name!r}: give one the "
        "reference's contig names (vcf repair --ref) first."
    )


def _index_of(vcf: str) -> str:
    for suffix in (".tbi", ".csi"):
        if Path(vcf + suffix).is_file():
            return vcf + suffix
    raise WGSExtractError(f"{vcf} has no index.")


def _strip_vcf_stem(path: str) -> tuple[str, bool]:
    """Return ``(stem, is_gvcf)`` after stripping ``.vcf(.gz|.bgz)`` and trailing ``.g``/``.gvcf``."""
    name = Path(path).name
    lower = name.lower()
    for ext in (".vcf.gz", ".vcf.bgz", ".vcf"):
        if lower.endswith(ext):
            name = name[: -len(ext)]
            lower = name.lower()
            break
    is_gvcf = False
    for gext in (".g", ".gvcf"):
        if lower.endswith(gext):
            name = name[: -len(gext)]
            is_gvcf = True
            break
    return name, is_gvcf


def _merged_vcf_filename(vcfs: list[str]) -> str:
    """Derive a descriptive merged filename that reflects all input VCFs.

    Examples:
    - ``NU-OXUZ-8122_snp.indel.g.vcf.gz`` + ``NU-OXUZ-8122_sv.cnv.vcf.gz``
      -> ``NU-OXUZ-8122_snp.indel.sv.cnv.g.vcf.gz``
    - ``snps.vcf.gz`` + ``sv.vcf.gz``
      -> ``snps_sv.vcf.gz``
    """
    parsed = [_strip_vcf_stem(v) for v in vcfs]
    stems = [s for s, _ in parsed]
    ext = ".g.vcf.gz" if any(g for _, g in parsed) else ".vcf.gz"

    # Find longest common prefix ending at a delimiter ('_', '-', '.') across all stems.
    prefix = ""
    if len(stems) >= 2:
        raw_common = stems[0]
        for s in stems[1:]:
            i = 0
            limit = min(len(raw_common), len(s))
            while i < limit and raw_common[i] == s[i]:
                i += 1
            raw_common = raw_common[:i]
        # Trim back to the last delimiter boundary so we don't split a token mid-word.
        delim_pos = max(
            raw_common.rfind("_"), raw_common.rfind("-"), raw_common.rfind(".")
        )
        if delim_pos > 0:
            prefix = raw_common[: delim_pos + 1]

    if prefix:
        tokens: list[str] = []
        seen: set[str] = set()
        for s in stems:
            rem = s[len(prefix) :].strip("_.-")
            for tok in rem.split("."):
                tok = tok.strip("_.-")
                if tok and tok.lower() not in seen:
                    seen.add(tok.lower())
                    tokens.append(tok)
        combined = (
            f"{prefix}{'.'.join(tokens)}"
            if tokens
            else f"{prefix.rstrip('_.-')}_merged"
        )
    else:
        uniq: list[str] = []
        seen_stems: set[str] = set()
        for s in stems:
            if s and s.lower() not in seen_stems:
                seen_stems.add(s.lower())
                uniq.append(s)
        combined = "_".join(uniq) if uniq else f"{input_stem(vcfs[0])}_merged"

    if len(combined) > 80:
        base = prefix.rstrip("_.-") if prefix else stems[0]
        combined = f"{base}_merged_{len(vcfs)}vcfs"

    candidate = f"{combined}{ext}"
    input_names = {Path(v).name.lower() for v in vcfs}
    if candidate.lower() in input_names:
        candidate = f"{combined}_merged{ext}"
    return candidate


def run_vcf_merge(params: VcfMergeParams) -> None:
    first = str(absolute_path(require_vcf_input(params)))
    vcfs = [first]
    for extra in params.extra_vcf or ():
        path = str(absolute_path(extra))
        if not any(same_path(path, vcf) for vcf in vcfs):
            vcfs.append(path)
    if len(vcfs) < 2:
        raise UsageError("vcf merge needs at least two VCFs: add --extra-vcf.")
    verify_paths_exist({f"VCF {index + 1}": vcf for index, vcf in enumerate(vcfs)})
    for vcf in vcfs:
        if not vcf.lower().endswith(_BGZF_SUFFIXES):
            raise UsageError(
                f"{Path(vcf).name} isn't a BGZF .vcf.gz: vcf compress recompresses it."
            )
    output = single_output_path(
        first, params.output, params.outdir, _merged_vcf_filename(vcfs)
    )
    if not output.lower().endswith(_BGZF_SUFFIXES):
        raise UsageError(f"--output {output} must end in .vcf.gz: it is BGZF VCF.")
    # (AI): by filesystem identity, so a hard link or a symlinked folder that
    # names an input another way is refused too.
    if any(same_path(output, vcf) for vcf in vcfs):
        raise WGSExtractError(f"Output {output} would overwrite an input.")
    result = current_result()
    for index, vcf in enumerate(vcfs):
        result.add_input(vcf, "vcf_input" if index == 0 else "extra_vcf")
    verify_dependencies(["bcftools", "tabix"])
    _refuse_mixed_builds(vcfs)
    for vcf in vcfs:
        ensure_vcf_indexed(vcf)
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    result.expect_output(output)
    logging.info(f"vcf merge: joining {len(vcfs)} VCFs into {output}")
    for vcf, name in merge_vcfs(vcfs, output, selected=params.sample):
        warn(
            "merge_sample_renamed",
            f"{Path(vcf).name} names its sample {name!r}; the merged VCF names "
            "it as the first VCF does. Merge only VCFs of the same person.",
            vcf=vcf,
            sample=name,
        )
    records = int(
        run_command(
            ["bcftools", "index", "-n", output], capture_output=True
        ).stdout.strip()
        or 0
    )
    result.add_output(
        output, "merged_variants", sources=vcfs, metrics={"records": records}
    )
    result.add_output(_index_of(output), "merged_variants_index")
    human_output(f"Wrote {output}: {records:,} records from {len(vcfs)} VCFs.")


cmd_vcf_merge = vcf_input_handler(VcfMergeParams, run_vcf_merge)
