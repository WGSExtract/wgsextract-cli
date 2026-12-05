"""Expected parent links and recorded sex, indexed by input position."""

import re
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from .results import warn
from .temp_directory import configured_temp_directory
from .utils import UsageError, WGSExtractError


@dataclass(frozen=True)
class PedigreeRecord:
    father: int
    mother: int
    sex: str


def parse_records(
    records: Sequence[str], input_count: int
) -> dict[int, PedigreeRecord]:
    result: dict[int, PedigreeRecord] = {}
    for record in records:
        if not re.fullmatch(r"[1-9][0-9]{0,5},[0-9]{1,6},[0-9]{1,6},[012]", record):
            raise UsageError(
                "Each pedigree record needs INPUT,FATHER,MOTHER,SEX, with "
                "one-based input positions and 0 for an unknown parent or sex."
            )
        sample, father, mother, sex = record.split(",")
        i, f, m = int(sample), int(father), int(mother)
        if i > input_count or i in result or i in (f, m) or (f and f == m):
            raise UsageError(
                "A pedigree record has duplicate or invalid input positions."
            )
        result[i] = PedigreeRecord(f, m, sex)
    graph = TopologicalSorter(
        {
            i: [parent for parent in (row.father, row.mother) if parent]
            for i, row in result.items()
        }
    )
    if any(
        parent and parent not in result
        for row in result.values()
        for parent in (row.father, row.mother)
    ):
        raise UsageError("Every parent position must have its own pedigree record.")
    try:
        graph.prepare()
    except CycleError as error:
        raise UsageError("Pedigree parent links cannot contain a cycle.") from error
    return result


def pedigree_rows(
    records: Mapping[int, PedigreeRecord], samples: Mapping[int, str]
) -> tuple[list[list[str]], set[frozenset[str]]]:
    rows: list[list[str]] = []
    pairs: set[frozenset[str]] = set()
    for i, record in records.items():
        if (sample := samples.get(i)) is None:
            continue
        parents = [
            samples.get(parent, "0") for parent in (record.father, record.mother)
        ]
        rows.append(["library", sample, *parents, record.sex, "0"])
        pairs.update(frozenset((sample, parent)) for parent in parents if parent != "0")
    return rows, pairs


def read_pedigree(ped: str) -> list[list[str]]:
    """Read space- or tab-separated PED/FAM rows for somalier."""
    rows = []
    with open(ped, encoding="utf-8") as file:
        for number, line in enumerate(file, start=1):
            fields = line.split()
            if not fields or fields[0].startswith("#"):
                continue
            if len(fields) < 5:
                raise WGSExtractError(
                    f"{ped} line {number}: a PED row needs family, sample, "
                    "father, mother and sex columns."
                )
            rows.append([*fields[:5], fields[5] if len(fields) > 5 else "-9"])
    return rows


def resolve_pedigree(
    records: Sequence[str], sample_names: Sequence[Sequence[str]]
) -> tuple[list[list[str]], set[frozenset[str]]]:
    parsed = parse_records(records, len(sample_names))
    samples = {
        position: name
        for position, names in enumerate(sample_names, start=1)
        if position in parsed
        and len(names) == 1
        and (name := names[0]) != "0"
        and not any(char.isspace() for char in name)
    }
    if skipped := sorted(parsed.keys() - samples.keys()):
        warn(
            "pedigree_unmapped_inputs",
            "Skipped expected family records without a single usable sample ID.",
            input_positions=",".join(map(str, skipped)),
        )
    return pedigree_rows(parsed, samples)


@contextmanager
def somalier_pedigree(
    rows: list[list[str]] | None, work: Path, *, private: bool
) -> Iterator[Path | None]:
    if rows is None or (private and not rows):
        yield None
        return
    directory = (
        tempfile.TemporaryDirectory(
            dir=configured_temp_directory(), prefix="wgse-pedigree-"
        )
        if private
        else nullcontext(str(work))
    )
    with directory as folder:
        ped = Path(folder) / "expected.ped"
        # Somalier reads only tab-separated pedigrees.
        ped.write_text("".join("\t".join(row) + "\n" for row in rows), encoding="utf-8", newline="\n")  # fmt: skip
        yield ped


def mask_unrecorded_pairs(
    rows: list[dict[str, str]], expected: set[frozenset[str]]
) -> None:
    for row in rows:
        # Unknown parentage is not evidence that two people are unrelated.
        if frozenset((row["sample_a"], row["sample_b"])) not in expected:
            row["expected_relatedness"] = "-1"
