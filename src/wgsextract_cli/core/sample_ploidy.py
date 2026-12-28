"""The sample's sex for bcftools call's sex-aware ploidy.

`bcftools call --ploidy GRCh38` defaults to F without a sample-to-sex
assignment, so a man's chrY would get ploidy 0 (no calls at all).
"""

import contextlib
import re
import tempfile
from collections.abc import Collection, Iterator, Sequence
from pathlib import Path
from typing import Protocol

from wgsextract_cli.core.alignment.metadata import get_bam_header, read_group_samples
from wgsextract_cli.core.builds import ploidy_preset
from wgsextract_cli.core.chromosomes import (
    accession_names_enabled,
    chromosome_aliases,
    strip_chr_prefix,
)
from wgsextract_cli.core.par_regions import par_regions_for_x_length
from wgsextract_cli.core.sample_types import is_sex
from wgsextract_cli.core.utils import UsageError, WGSExtractError


class _PloidySource(Protocol):
    @property
    def confirmed_build(self) -> str | None: ...
    @property
    def ploidy_file(self) -> str | None: ...


def variant_sex(
    path: str, override: str | None, *policies: str
) -> tuple[str | None, str | None]:
    """Resolve a variant file's sex without scanning reads or borrowing facts."""
    from wgsextract_cli.core.results import warn
    from wgsextract_cli.core.sample_context import known

    fact = known("sex", path) if override is None else None
    codes = {"M": "M", "XY": "M", "F": "F", "XX": "F"}
    policy_sex = next((value for value in policies if value in codes), None)
    policy = codes[policy_sex] if policy_sex else None
    if override is not None:
        sex, source = override, "override"
    elif fact is not None and fact.source == "override" and is_sex(fact.value):
        sex, source = fact.value, "workspace_override"
    elif policy is not None:
        return policy, None
    elif fact is not None and is_sex(fact.value):
        sex, source = fact.value, "workspace_detected"
    else:
        return None, None
    code = sex[0]
    if policy is not None and policy != code:
        warn(
            "panel_sex_policy_conflict",
            "The selected sex disagrees with the calling policy; genotypes and "
            "reference evidence are not rewritten.",
            sex=sex,
            policy_sex=policy_sex,
        )
    return code, source


def ploidy_args(
    ploidy: str | None,
    ploidy_file: str | None,
    lib: _PloidySource,
    *,
    options: str | None = "--ploidy or --ploidy-file",
    assembly_option: bool = False,
) -> list[str]:
    """bcftools call's ploidy options, the one policy every caller shares:
    the explicit choice, else the reference library's ploidy file, else
    bcftools' GRCh37/GRCh38 preset for a confirmed build. T2T (whose PARs
    aren't GRCh38's) and unconfirmed builds get no guess, naming ``options``
    (the command's own ploidy flags, or None when it has none) and the
    library file that would serve them."""
    if not ploidy and not ploidy_file:
        ploidy_file = lib.ploidy_file
    if ploidy_file:
        from wgsextract_cli.core.variant_files import verify_paths_exist

        verify_paths_exist({"--ploidy-file": ploidy_file})
        return ["--ploidy-file", ploidy_file]
    if ploidy:
        return ["--ploidy", ploidy]
    # bcftools' predefined GRCh37/GRCh38 ploidy covers both X and chrX naming.
    build = lib.confirmed_build
    if preset := ploidy_preset(build):
        return ["--ploidy", preset]
    library_file = f"ploidy_{build}.txt" if build else "ploidy.txt"
    fix = f"Pass {options}, or add" if options else "Add"
    reason = (
        "the build is not confirmed by the input header or reference; "
        "names and contig counts are not enough. "
        if not build
        else "bcftools' presets fit only GRCh37 and GRCh38, whose "
        "sex-chromosome PARs differ from those of other builds. "
    )
    assembly = (
        " If you know the input is GRCh37 or GRCh38, pass --assembly."
        if not build and assembly_option
        else ""
    )
    raise WGSExtractError(
        "Ploidy could not be chosen for this reference (reference build: "
        f"{build or 'unknown'}): {reason}"
        f"{fix} {library_file} to the reference library.{assembly}"
    )


def alignment_samples(alignment: str) -> list[str]:
    """The sample names bcftools mpileup gives an alignment: its read groups'
    SM, or the file name as given when it has none."""
    return read_group_samples(get_bam_header(alignment)) or [alignment]


def _region_contigs(region: str | None) -> set[str] | None:
    """Contigs in a plain bcftools region list; unknown syntax stays sex-aware."""
    if not region:
        return None
    from wgsextract_cli.core.region_selection import (
        comma_region_items,
        region_coordinates,
    )

    try:
        return {
            region_coordinates(part)[0]
            for part in comma_region_items(region, strict=True)
        }
    except ValueError:
        return None


def sex_dependent_ploidy(
    ploidy_args: list[str],
    region: str | None = None,
    *,
    contigs: set[str] | None = None,
) -> bool:
    """Whether the ploidy distinguishes the sexes: a predefined assembly or a
    file with M or F lines. bcftools rejects a samples file declaring a sex the
    ploidy doesn't (a numeric --ploidy 1 or 2)."""
    contigs = _region_contigs(region) if region else contigs
    if "--ploidy" in ploidy_args:
        preset = ploidy_args[ploidy_args.index("--ploidy") + 1]
        if preset.isdigit():
            return False
        if contigs is not None and preset in {"GRCh37", "GRCh38"}:
            autosomes = {str(i) for i in range(1, 23)} | {"m", "mt"}
            return any(
                strip_chr_prefix(c.lower()).lower() not in autosomes for c in contigs
            )
        return True
    if "--ploidy-file" in ploidy_args:
        path = ploidy_args[ploidy_args.index("--ploidy-file") + 1]
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except OSError:
            return False
        rows = [
            line.split()
            for line in lines
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if not any(len(row) >= 4 and row[3] in {"M", "F"} for row in rows):
            return False
        if contigs is None:
            contigs = {row[0] for row in rows if row}
        for contig in contigs:
            relevant = [
                row for row in rows if row[0] in {"*", contig}
            ] + accession_ploidy_rules(rows, [contig])
            # Be conservative about malformed/custom tables and overlapping
            # rules: only skip a scan when all applicable rules agree, and
            # every sex-specific interval has an identical opposite-sex rule.
            if any(len(row) != 5 for row in relevant):
                return True
            if len({row[4] for row in relevant}) > 1:
                return True
            rules = {tuple(row) for row in relevant}
            for chrom, start, end, sex, ploidy in rules:
                if sex == "*":
                    continue
                opposite = {"M": "F", "F": "M"}.get(sex)
                if (
                    opposite is None
                    or (chrom, start, end, opposite, ploidy) not in rules
                ):
                    return True
        return False
    return False


def _sex_aware(ploidy_args: list[str], region: str | None = None) -> bool:
    return sex_dependent_ploidy(ploidy_args, region)


def accession_ploidy_rules(
    rows: Sequence[Sequence[str]], contigs: Collection[str]
) -> list[list[str]]:
    """The rules a ploidy table gives a chromosome by its standard name, for
    each of ``contigs`` named by accession. bcftools matches names literally,
    so without them a man's NC_000023.11 is called diploid. A contig the
    table names itself keeps only its own rules."""
    named = {row[0] for row in rows if row}
    rules = []
    for contig in contigs:
        if contig in named or not names_by_accession(contig):
            continue
        source = next(
            (a for a in chromosome_aliases(ploidy_contig_kind(contig)) if a in named),
            None,
        )
        rules += [[contig, *row[1:]] for row in rows if row and row[0] == source]
    return rules


def names_by_accession(contig: str) -> bool:
    """Whether a primary chromosome is named by accession, not as chrN or N."""
    if not accession_names_enabled():
        return False
    kind = ploidy_contig_kind(contig)
    return len(contig) >= 8 and (kind in {"X", "Y", "M"} or kind.isdigit())


@contextlib.contextmanager
def accession_ploidy_args(
    ploidy_args: list[str], contigs: Collection[str], directory: str
) -> Iterator[list[str]]:
    """Call arguments to add after ``ploidy_args`` so that they also cover
    accession-named contigs; none when no rule applies to one."""
    accessions = [c for c in contigs if names_by_accession(c)]
    if not accessions or not ploidy_args:
        yield []
        return
    from wgsextract_cli.core.reference_evidence import ploidy_definitions

    rows = ploidy_definitions(ploidy_args)
    extra = accession_ploidy_rules(rows, accessions)
    if not extra:
        yield []
        return
    # Added last, the copies introduce no sex the table hasn't: bcftools calls
    # an unassigned sample as the last sex a table introduces.
    text = "".join("\t".join(row) + "\n" for row in [*rows, *extra])
    with _argument_file(directory, ".contigs.ploidy.txt", text) as path:
        yield ["--ploidy-file", path]


@contextlib.contextmanager
def _argument_file(directory: str, suffix: str, text: str) -> Iterator[str]:
    with tempfile.NamedTemporaryFile(
        "w", suffix=suffix, dir=directory, delete=False, encoding="utf-8", newline="\n"
    ) as f:
        f.write(text)
    try:
        yield f.name
    finally:
        Path(f.name).unlink(missing_ok=True)


def assigns_male(sex_args: Sequence[str]) -> bool:
    """Whether ``sex_samples_args`` assigned male ploidy, by sample or default."""
    if "--samples-file" in sex_args:
        return not sex_args[sex_args.index("--samples-file") + 1].endswith(
            _FEMALE_SAMPLES_SUFFIX
        )
    return any(arg.endswith(_MALE_PLOIDY_SUFFIX) for arg in sex_args)


_MALE_PLOIDY_SUFFIX = ".male.ploidy.txt"
_FEMALE_SAMPLES_SUFFIX = ".female.samples.txt"


def _default_ploidy(ploidy_args: list[str], sex: str) -> str:
    option, source = ploidy_args
    if option == "--ploidy-file":
        lines = Path(source).read_text(encoding="utf-8").splitlines()
    else:
        from wgsextract_cli.core.reference_evidence import ploidy_definitions

        lines = ["\t".join(row) for row in ploidy_definitions(ploidy_args)]

    def selected(line: str) -> bool:
        return not line.lstrip().startswith("#") and line.split()[3:4] == [sex[0]]

    if not any(map(selected, lines)):
        raise WGSExtractError(
            f"bcftools ploidy {source!r} has no rules for {sex.lower()} samples."
        )
    # Without a sample list bcftools uses the last distinct sex encountered.
    # Keep other rows: even an interval for another sex can affect defaults.
    return "".join(f"{line}\n" for line in sorted(lines, key=selected))


@contextlib.contextmanager
def sex_samples_args(
    alignment: str,
    directory: str,
    ploidy_args: list[str],
    *,
    region: str | None = None,
    reference: str | None = None,
) -> Iterator[list[str]]:
    """Call arguments assigning the sample's sex for sex-dependent ploidy.
    Unknown sex refuses sex-dependent calling. Regions whose ploidy is the
    same for both sexes need no whole-alignment sex scan."""
    from wgsextract_cli.core.ref_library.models import sequence_lengths

    if not alignment.lower().endswith((".bam", ".cram")):
        yield []
        return
    contigs = set(sequence_lengths(get_bam_header(alignment)))
    with accession_ploidy_args(ploidy_args, contigs, directory) as named:
        with _sex_args(
            alignment,
            directory,
            named or ploidy_args,
            region=region,
            contigs=None if region else contigs,
            reference=reference,
        ) as sex_args:
            yield [*named, *sex_args]


@contextlib.contextmanager
def _sex_args(
    alignment: str,
    directory: str,
    ploidy_args: list[str],
    *,
    region: str | None,
    contigs: set[str] | None,
    reference: str | None,
) -> Iterator[list[str]]:
    from wgsextract_cli.core.alignment.metrics import sample_sex_evidence
    from wgsextract_cli.core.reference_evidence import ploidy_definitions
    from wgsextract_cli.core.results import current_result

    if not sex_dependent_ploidy(ploidy_args, region, contigs=contigs):
        yield []
        return
    sex, observed, declared = sample_sex_evidence(
        alignment, directory, reference=reference
    )
    current_result().add_metrics(
        effective_sex=sex,
        declared_sex=declared,
        observed_sex=observed.sex,
        sex_method=observed.method,
        sex_confidence=observed.confidence,
    )
    if sex not in {"Male", "Female"}:
        raise UsageError(
            f"Unknown sex for {alignment}: refusing sex-dependent ploidy. "
            "Declare sex with `library facts set --input FILE --sex Male|Female`, "
            "or explicitly choose numeric --ploidy or a sex-independent ploidy file."
        )
    rows = ploidy_definitions(ploidy_args) if "--ploidy-file" in ploidy_args else []
    # Presets default to F, but a custom table may introduce M last.
    if sex == "Female" and not any(row[3] == "F" for row in rows):
        yield []
        return
    table = None
    if sex == "Male" and rows and not any(row[3] == "M" for row in rows):
        # bcftools requires M to be declared even when the wildcard applies.
        # Introduce it last so it is also the default for unlistable names.
        for row in reversed(rows):
            if row[:4] == ["*", "*", "*", "*"]:
                table = "".join("\t".join(rule) + "\n" for rule in rows)
                table += f"*\t*\t*\tM\t{row[4]}\n"
                break
    names = alignment_samples(alignment)
    # call's samples-file parser splits on whitespace and treats # as a
    # comment. Set the default for all samples instead of renaming/subsetting.
    use_default = any(
        not name or name.startswith("#") or any(c.isspace() for c in name)
        for name in names
    )
    if use_default and table is None:
        table = _default_ploidy(ploidy_args, sex)
    with contextlib.ExitStack() as files:
        args = []
        if table is not None:
            suffix = _MALE_PLOIDY_SUFFIX if sex == "Male" else ".female.ploidy.txt"
            path = files.enter_context(_argument_file(directory, suffix, table))
            args.extend(["--ploidy-file", path])
        if not use_default:
            suffix = ".samples.txt" if sex == "Male" else _FEMALE_SAMPLES_SUFFIX
            text = "".join(f"{name}\t{sex[0]}\n" for name in names)
            path = files.enter_context(_argument_file(directory, suffix, text))
            args.extend(["--samples-file", path])
        yield args


_SEX_LABELS = {
    "male": "Male",
    "m": "Male",
    "xy": "Male",
    "female": "Female",
    "f": "Female",
    "xx": "Female",
}

_X_ACCESSION_RE = re.compile(r"(?:NC_000023|CM000685|NC_060947|CP086568)\.\d+$")
_Y_ACCESSION_RE = re.compile(r"(?:NC_000024|CM000686|NC_060948|CP086569)\.\d+$")
_MT_ACCESSION_RE = re.compile(r"NC_012920\.\d+$")


def ploidy_contig_kind(chrom: str) -> str:
    """Normalize primary sex/mitochondrial contig names including RefSeq/GenBank accessions."""
    key = strip_chr_prefix(chrom, ignore_case=True).upper()
    if key in {"M", "MT"} or _MT_ACCESSION_RE.fullmatch(key):
        return "M"
    if key == "X" or _X_ACCESSION_RE.fullmatch(key):
        return "X"
    if key == "Y" or _Y_ACCESSION_RE.fullmatch(key):
        return "Y"
    return key


def normalize_sex_label(value: str | None) -> str | None:
    """Normalize a sex declaration to ``'Male'``, ``'Female'``, or ``None``."""
    if value is None:
        return None
    return _SEX_LABELS.get(value.strip().lower())


def expected_chrx_ploidy(
    chrom: str,
    pos: int,
    x_length: int | None,
    sex: str | None,
) -> int | None:
    """Expected ploidy at 1-based ``(chrom, pos)`` with explicit PAR1/PAR2 chrX handling.

    Returns ``2`` for autosomes, female chrX, and loci inside explicit GRCh37/GRCh38/T2T
    PAR1/PAR2 intervals; ``1`` for male non-PAR chrX (including coordinates outside PAR1/PAR2
    outer boundaries) and mitochondrial contigs; ``0`` for female chrY; and ``None`` whenever
    sex or PAR boundaries are unknown on a sex-dependent locus (never silently assuming
    diploid on non-PAR chrX).
    """
    key = ploidy_contig_kind(chrom)
    norm_sex = normalize_sex_label(sex)
    if key == "M":
        return 1
    if key == "Y":
        if norm_sex == "Male":
            return 1
        if norm_sex == "Female":
            return 0
        return None
    if key != "X":
        return 2
    if norm_sex == "Female":
        return 2
    par_info = par_regions_for_x_length(x_length)
    if par_info is None:
        return None
    if any(lo <= pos <= hi for lo, hi in par_info.x_pars):
        return 2
    return 1 if norm_sex == "Male" else None


def split_chrx_interval_by_par(
    chrom: str,
    start1: int,
    end1: int,
    x_length: int | None,
) -> list[tuple[int, int, bool | None]]:
    """Split a 1-based inclusive interval into explicit PAR1/PAR2 vs non-PAR segments.

    Each item is ``(seg_start1, seg_end1, is_nonpar)`` where ``is_nonpar`` is:
    - ``False`` for autosomes or loci inside explicit chrX PAR1/PAR2 intervals,
    - ``True`` for chrX intervals outside both PAR1 and PAR2 (including pre-PAR1 and post-PAR2),
    - ``None`` for chrX when ``x_length`` has no known PAR boundaries.
    """
    if ploidy_contig_kind(chrom) != "X":
        return [(start1, end1, False)]
    par_info = par_regions_for_x_length(x_length)
    if par_info is None:
        return [(start1, end1, None)]
    pars = par_info.x_pars
    segments: list[tuple[int, int, bool | None]] = []
    cursor = start1
    for par_lo, par_hi in pars:
        if cursor > end1:
            break
        if par_hi < cursor:
            continue
        if par_lo > end1:
            break
        if cursor < par_lo:
            segments.append((cursor, min(end1, par_lo - 1), True))
            cursor = par_lo
        par_seg_hi = min(end1, par_hi)
        if cursor <= par_seg_hi:
            segments.append((cursor, par_seg_hi, False))
            cursor = par_seg_hi + 1
    if cursor <= end1:
        segments.append((cursor, end1, True))
    return segments
