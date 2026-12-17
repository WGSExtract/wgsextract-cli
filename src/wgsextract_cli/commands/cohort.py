"""Local research summaries over a versioned cohort manifest."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.api._specs.cohort import (
    CohortAnalysisParams,
    CohortDisclosureParams,
    CohortSummarizeParams,
)
from wgsextract_cli.commands.cohort_counts import CohortRow, chromosome_rows
from wgsextract_cli.commands.cohort_inputs import (
    Cohort,
    local_path,
    read_cohort,
    verify_artifact,
)
from wgsextract_cli.commands.cohort_qc import join
from wgsextract_cli.commands.cohort_vcf import Prepared, prepare_participant
from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.builds import build_from_chr1_length
from wgsextract_cli.core.config import typed_settings
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.reference_resolver import read_fai_lengths
from wgsextract_cli.core.region_selection import Intervals, selected_intervals
from wgsextract_cli.core.result_card import CARD_SUFFIX, FAILED_MANIFEST
from wgsextract_cli.core.results import (
    MANIFEST_SUFFIX,
    current_result,
    human_output,
    manifest_dir_for,
    warn,
)
from wgsextract_cli.core.table_writer import (
    Column,
    TableWriter,
    check_format,
    provenance,
    table_path,
)
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_confidence import Thresholds
from wgsextract_cli.core.variant_files import chromosome_aliases
from wgsextract_cli.core.variant_table import COLUMNS, INTEGER, REAL, Row
from wgsextract_cli.policy import effective_cohort_minimums

_SCHEMA = "wgsextract.cohort_variants/2"
_EXPORT_SCHEMA = "wgsextract.cohort_export/1"
_AUTOSOME = re.compile(r"(?:chr)?(?:[1-9]|1[0-9]|2[0-2])\Z")
_COLUMNS = (
    *COLUMNS[:4],
    Column("ac", INTEGER, "Number of called copies of this ALT."),
    Column("an", INTEGER, "Number of eligible called chromosomes at this locus."),
    Column("af", REAL, "AC/AN; null when AN is zero."),
    Column("n_het", INTEGER, "Diploid participants carrying one copy of this ALT."),
    Column(
        "n_hom_alt", INTEGER, "Diploid participants carrying two copies of this ALT."
    ),
    Column("n_hemi", INTEGER, "Haploid participants carrying this ALT."),
    Column("callable_samples", INTEGER, "Participants with a complete eligible call."),
    Column(
        "reference_called_samples", INTEGER, "Participants called entirely reference."
    ),
    Column(
        "not_assessed_samples",
        INTEGER,
        "Participants without evidence that the locus was assessed.",
    ),
    Column(
        "uncallable_samples",
        INTEGER,
        "Participants with assessed but ineligible, missing or contradictory evidence.",
    ),
    Column(
        "below_disclosure_threshold",
        "BOOLEAN",
        "Row did not meet disclosure thresholds.",
    ),
)
_EXPORT_COLUMNS = (
    *COLUMNS[:4],
    Column("carriers", INTEGER, "Callable participants carrying this ALT."),
)


@dataclass
class Disclosure:
    samples: int
    min_samples: int
    min_allele_count: int
    min_carriers: int
    flagged_rows: int = 0
    below: Counter[str] = field(default_factory=Counter)

    @classmethod
    def from_params(cls, params: CohortDisclosureParams, cohort: Cohort) -> Disclosure:
        defaults = typed_settings()
        minimums = effective_cohort_minimums(
            min_samples=params.min_samples or defaults.cohort_min_samples,
            min_allele_count=params.min_allele_count
            or defaults.cohort_min_allele_count,
            min_carriers=params.min_carriers or defaults.cohort_min_carriers,
        )
        return cls(
            len(cohort.participants),
            minimums.min_samples,
            minimums.min_allele_count,
            minimums.min_carriers,
        )

    def allows(self, row: CohortRow) -> bool:
        carriers = row.carriers
        checks = (
            ("callable_samples", row.callable_samples < self.min_samples),
            ("allele_count", row.ac < self.min_allele_count),
            ("carriers", carriers < self.min_carriers),
            ("non_carriers", row.callable_samples - carriers < self.min_carriers),
        )
        reasons = [reason for reason, failed in checks if failed]
        flagged = bool(reasons) or self.samples < self.min_samples
        self.below.update(reasons)
        self.flagged_rows += flagged
        return not flagged

    def rows(
        self, rows: Iterable[CohortRow], export: TableWriter | None
    ) -> Iterator[Row]:
        for row in rows:
            allowed = self.allows(row)
            if export is not None and allowed:
                export.write([(row.chrom, row.pos, row.ref, row.alt, row.carriers)])
            yield (*row, not allowed)

    def warn(self) -> None:
        if self.samples < self.min_samples:
            warn(
                "cohort_small_cohort",
                f"Cohort size ({self.samples:,}) is below the disclosure minimum ({self.min_samples:,}).",
                samples=self.samples,
                min_samples=self.min_samples,
            )
        for reason, minimum in (
            ("callable_samples", self.min_samples),
            ("allele_count", self.min_allele_count),
            ("carriers", self.min_carriers),
            ("non_carriers", self.min_carriers),
        ):
            if count := self.below[reason]:
                warn(
                    f"cohort_low_{reason}",
                    f"{count:,} cohort allele row(s) fall below the disclosure minimum for {reason.replace('_', ' ')}.",
                    rows=count,
                    minimum=minimum,
                )


def _scope(params: CohortAnalysisParams, lengths: dict[str, int]) -> Intervals:
    autosomes = {chrom: n for chrom, n in lengths.items() if _AUTOSOME.fullmatch(chrom)}
    aliases: dict[str, str] = {}
    for chrom in autosomes:
        for alias in chromosome_aliases(chrom):
            if alias in aliases and aliases[alias] != chrom:
                raise UsageError("The reference contains ambiguous autosome aliases.")
            aliases[alias] = chrom
    if not params.region and params.bed is None:
        if not autosomes:
            raise UsageError("The reference has no supported autosomes.")
        return {chrom: [(0, n)] for chrom, n in autosomes.items()}
    if params.region and params.bed is not None:
        raise UsageError("Choose --region or --bed, not both.")
    try:
        if params.bed is not None:
            bed = local_path(Path.cwd(), str(params.bed))
            if not bed.name.lower().endswith((".bed", ".bed.gz")) or not bed.is_file():
                raise ValueError
            selection = str(bed)
        else:
            assert params.region is not None
            return selected_intervals(
                params.region, autosomes, commas=True, files=False
            )
        # Resolve aliases, then merge again to union intervals supplied under
        # both names (e.g., one BED uses both chr1 and 1).
        intervals = selected_intervals(
            selection,
            {alias: autosomes[chrom] for alias, chrom in aliases.items()},
            commas=True,
        )
        canonical = ",".join(
            f"{aliases[alias]}:{start + 1}-{end}"
            for alias, ranges in intervals.items()
            for start, end in ranges
        )
        return selected_intervals(canonical, autosomes, commas=True)
    except (OSError, ValueError) as error:
        raise UsageError(
            "Cohort scope must cover a reference autosome; use --region or local --bed."
        ) from error


def _load_reference(cohort: Cohort) -> dict[str, int]:
    verify_artifact(cohort.reference, "the reference FASTA")
    verify_artifact(cohort.reference_index, "the FASTA index")
    with cohort.reference.path.open("rb") as stream:
        if stream.read(1) != b">":
            raise UsageError("Cohort analysis requires an indexed, uncompressed FASTA.")
    lengths = read_fai_lengths(cohort.reference.path)
    if not lengths or any(n <= 0 for n in lengths.values()):
        raise UsageError("The bound reference FASTA index is invalid.")
    if build_from_chr1_length(lengths) not in {None, cohort.build}:
        raise UsageError(
            "Reference/build mismatch: the FASTA disagrees with the cohort assembly."
        )
    return lengths


def _refuse_collisions(targets: Iterable[Path], inputs: set[Path]) -> None:
    # Resolved strings alone miss hard links and differently cased names on
    # case-insensitive filesystems.
    def identity(path: Path) -> tuple[int, int] | None:
        try:
            stat = path.stat()
            return stat.st_dev, stat.st_ino
        except FileNotFoundError:
            return None
        except OSError as error:
            raise UsageError(
                "Could not verify the cohort's input/output paths."
            ) from error

    existing = {file_id for path in inputs if (file_id := identity(path)) is not None}
    for target in targets:
        if (
            local_path(target.parent, target.name) in inputs
            or identity(target) in existing
        ):
            raise UsageError("Cohort outputs must not overwrite an input file.")


@dataclass(frozen=True)
class CohortAnalysis:
    params: CohortAnalysisParams
    cohort: Cohort
    outdir: Path
    min_relatedness: float
    thresholds: Thresholds

    @classmethod
    def load(cls, params: CohortAnalysisParams) -> CohortAnalysis:
        requested_relatedness = (
            typed_settings().cohort_min_relatedness
            if params.min_relatedness is None
            else params.min_relatedness
        )
        minimums = effective_cohort_minimums(min_relatedness=requested_relatedness)
        return cls(
            params,
            read_cohort(params.cohort_manifest),
            local_path(Path.cwd(), str(params.outdir or Path.cwd())),
            minimums.min_relatedness,
            Thresholds(
                params.min_depth, params.min_depth, params.min_gq, params.min_gq
            ),
        )

    def check_targets(
        self, stem: Path, targets: Iterable[Path], *, extra_inputs: Iterable[Path] = ()
    ) -> None:
        cohort = self.cohort
        inputs = {
            cohort.reference.path,
            cohort.reference_index.path,
            local_path(Path.cwd(), str(self.params.cohort_manifest)),
            *(
                artifact.path
                for person in cohort.participants
                for artifact in person.artifacts
            ),
            *extra_inputs,
        }
        if self.params.bed is not None:
            inputs.add(local_path(Path.cwd(), str(self.params.bed)))
        if cohort.relatedness:
            inputs.update(artifact.path for artifact in cohort.relatedness.artifacts)
        _refuse_collisions(
            (
                *targets,
                *(
                    manifest_dir_for(self.outdir) / (stem.name + suffix)
                    for suffix in (MANIFEST_SUFFIX, FAILED_MANIFEST)
                ),
                *(
                    stem.with_name(stem.name + suffix)
                    for suffix in (CARD_SUFFIX, ".failed" + CARD_SUFFIX)
                ),
            ),
            inputs,
        )

    @contextmanager
    def prepare(self) -> Iterator[CohortScan]:
        lengths = _load_reference(self.cohort)
        scope = _scope(self.params, lengths)
        self.outdir.mkdir(parents=True, exist_ok=True)
        with scratch_directory(self.outdir, ".wgse_cohort_") as work:
            prepared = []
            for number, person in enumerate(self.cohort.participants, 1):
                checkpoint()
                prepared.append(
                    prepare_participant(
                        self.cohort, person, number, lengths, Path(work, str(number))
                    )
                )
            joined = join(
                self.cohort,
                [item.primary_sample_names for item in prepared],
                self.min_relatedness,
            )
            yield CohortScan(prepared, lengths, scope, self.thresholds, joined)


@dataclass(frozen=True)
class CohortScan:
    prepared: list[Prepared]
    lengths: dict[str, int]
    scope: Intervals
    thresholds: Thresholds
    joined: list[dict[str, object]]

    def rows(self) -> Iterator[CohortRow]:
        for chrom, length in self.lengths.items():
            if chrom in self.scope:
                checkpoint()
                yield from chromosome_rows(
                    self.prepared, chrom, length, self.scope[chrom], self.thresholds
                )


def run_summary(params: CohortSummarizeParams) -> None:
    verify_dependencies(["bcftools"])
    check_format(params.table_format)
    analysis = CohortAnalysis.load(params)
    cohort, outdir = analysis.cohort, analysis.outdir
    disclosure = Disclosure.from_params(params, cohort)
    stem = outdir / "cohort.variants"
    output = table_path(stem, params.table_format)
    export_path = (
        table_path(outdir / "cohort.variants.export", params.table_format)
        if params.export
        else None
    )
    tables = [output, export_path] if export_path is not None else [output]
    private = outdir / "cohort.participants.private.json"
    targets = [
        *(Path(path) for path in tables),
        *(
            index
            for path in tables
            for suffix in (".bai", ".crai", ".csi", ".tbi", ".idx")
            for index in (Path(path + suffix), Path(path).with_suffix(suffix))
        ),
    ]
    if params.include_identifiers:
        targets.append(private)
    analysis.check_targets(stem, targets)
    result = current_result()
    # Only allowlisted metadata: never inherit a sample table's footer.
    metadata = provenance(
        reference_build=cohort.build,
        sorted_by="reference contig order, position, ALT",
        schema=_SCHEMA,
        caller=cohort.caller,
        sample_count=str(len(cohort.participants)),
        min_depth=str(params.min_depth),
        min_gq=str(params.min_gq),
    )
    with analysis.prepare() as scan:
        joined = scan.joined
        with ExitStack() as stack:
            export = (
                stack.enter_context(
                    TableWriter(
                        export_path,
                        _EXPORT_COLUMNS,
                        params.table_format,
                        metadata={
                            "schema": _EXPORT_SCHEMA,
                            "reference_build": cohort.build,
                        },
                        private=True,
                    )
                )
                if export_path is not None
                else None
            )
            table = stack.enter_context(
                TableWriter(
                    output,
                    _COLUMNS,
                    params.table_format,
                    metadata=metadata,
                    private=True,
                )
            )
            table.write(disclosure.rows(scan.rows(), export))
        rows = table.rows
    result.set_manifest_stem(stem)
    result.add_output(output, "cohort_variant_table", metrics={"rows": rows})
    if export is not None and export_path is not None:
        result.add_output(
            export_path, "cohort_variant_export", metrics={"rows": export.rows}
        )
        human_output(f"{export.rows:,} cohort export rows: {export_path}")
    if params.include_identifiers:
        atomic_write(
            private,
            (
                json.dumps(
                    {
                        "schema": "wgsextract.cohort_participants/1",
                        "participants": joined,
                    },
                    indent=2,
                )
                + "\n"
            ).encode("utf-8"),
        )
        result.add_output(private, "private_cohort_participants", kind="json")
    result.add_metrics(
        rows=rows,
        samples=len(cohort.participants),
        ancestry_available=sum(row["ancestry"] is not None for row in joined),
        reference_build=cohort.build,
        caller=cohort.caller,
        table_schema=_SCHEMA,
        min_depth=params.min_depth,
        min_gq=params.min_gq,
        min_samples=disclosure.min_samples,
        min_allele_count=disclosure.min_allele_count,
        min_carriers=disclosure.min_carriers,
        min_relatedness=analysis.min_relatedness,
        disclosure_flagged_rows=disclosure.flagged_rows,
    )
    disclosure.warn()
    warn(
        "cohort_sensitive_summary",
        "Exact cohort counts are sensitive even without sample names; keep them private.",
    )
    human_output(f"{rows:,} cohort allele rows: {output}")
