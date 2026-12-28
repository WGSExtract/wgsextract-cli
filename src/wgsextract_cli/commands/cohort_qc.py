"""Join previously computed QC only to the participant and files it describes."""

from __future__ import annotations

import csv
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from wgsextract_cli.commands.cohort_inputs import (
    Artifact,
    Cohort,
    Participant,
    Relatedness,
    ancestry_join,
    read_json,
    verify_artifact,
)
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.results import fingerprint, warn
from wgsextract_cli.core.sample_types import is_superpopulation
from wgsextract_cli.core.utils import UsageError


def _qc_result(artifact: Artifact, command: str, label: str) -> dict[str, Any]:
    verify_artifact(artifact, label)
    data = read_json(artifact.path)
    if str(data.get("command") or "") != command or data.get("status") != "ok":
        raise ValueError
    return data


def _contamination(person: Participant, number: int) -> dict[str, object] | None:
    if person.alignment is None:
        return None
    label = f"participant #{number}'s"
    verify_artifact(person.alignment, f"{label} QC alignment")
    if person.contamination is None:
        return None
    try:
        qc = _qc_result(
            person.contamination, "qc contamination", f"{label} contamination result"
        )
        bindings = [
            row["fingerprint"] for row in qc["inputs"] if row["role"] == "input"
        ]
        if bindings != [fingerprint(person.alignment.path)]:
            raise ValueError
        metrics = qc["metrics"]
        value, confidence = metrics["freemix"], metrics["freemix_confidence"]
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or not 0 <= value <= 1
        ):
            raise ValueError
        if confidence not in {"high", "medium", "low"}:
            raise ValueError
        return {"freemix": value, "confidence": confidence}
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise UsageError(
            f"Unusable or mismatched {label} contamination result."
        ) from error


def _records(artifact: Artifact, fields: set[str]) -> Iterable[dict[str, str]]:
    if artifact.path.suffix.lower() != ".tsv":
        raise ValueError
    with artifact.path.open(encoding="utf-8", newline="") as stream:
        records = csv.DictReader(stream, delimiter="\t")
        if not fields.issubset(records.fieldnames or ()):
            raise ValueError
        for row in records:
            if any(row.get(field) is None for field in fields):
                raise ValueError
            yield row


def _read_relatedness(
    relatedness: Relatedness,
    participants: tuple[Participant, ...],
    primary_sample_names: Sequence[list[str]],
    minimum: float,
) -> dict[int, dict[str, object]]:
    qc = _qc_result(relatedness.result, "ancestry relate", "the relatedness result")
    for table, role in (
        (relatedness.samples, "relate_samples"),
        (relatedness.pairs, "relate_pairs"),
    ):
        verify_artifact(table, f"the {role} table")
        matching = [row["fingerprint"] for row in qc["outputs"] if row["role"] == role]
        if matching != [fingerprint(table.path)]:
            raise ValueError
    inputs: dict[str, set[Path]] = defaultdict(set)
    input_samples: dict[tuple[str, Path], set[str]] = {}
    for row in qc["inputs"]:
        if row["role"] == "input" and isinstance(row.get("fingerprint"), str):
            digest = row["fingerprint"]
            path = Path(row["path"])
            inputs[digest].add(path)
            artifact = row.get("artifact")
            samples = artifact.get("samples") if isinstance(artifact, dict) else None
            if isinstance(samples, list) and all(isinstance(s, str) for s in samples):
                input_samples[digest, path] = set(samples)
    sources: dict[Path, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    originals: dict[Path, set[str]] = defaultdict(set)
    complete_origins: set[Path] = set()
    for index, (person, names) in enumerate(
        zip(participants, primary_sample_names, strict=True)
    ):
        for artifact, vcf_names in ((person.variants, names), (person.alignment, [])):
            if artifact is None or (digest := fingerprint(artifact.path)) is None:
                continue
            if digest not in inputs:
                continue
            # The prior manifest may name a symlink or old path. It only
            # supplies aliases for an already verified fingerprint; never open it.
            for source in inputs[digest] | {artifact.path}:
                sources[source][person.sample].add(index)
                raw_names = vcf_names or input_samples.get((digest, source))
                if raw_names:
                    complete_origins.add(source)
                originals[source].update(raw_names or [person.sample])
    by_sample: dict[str, int] = {}
    joined: dict[int, dict[str, object]] = {}
    observations: dict[Path, list[dict[str, str]]] = defaultdict(list)
    for row in _records(
        relatedness.samples,
        {"input", "sample", "sex", "sex_confidence", "called_sites_only"},
    ):
        # Never follow a path named by an earlier result or by the table.
        source = Path(row["input"])
        if source in sources:
            observations[source].append(row)
    for source, rows in observations.items():
        observed_names = {row["sample"] for row in rows}
        prefix = f"{input_stem(source)}_"
        # ancestry relate applies its prefix to all samples from a file, or to none.
        prefixed = {prefix + name for name in originals[source]}
        if source not in complete_origins:
            observed_names.intersection_update(originals[source] | prefixed)
            if not observed_names:
                continue
        is_raw = observed_names <= originals[source]
        is_prefixed = observed_names <= prefixed
        if is_raw == is_prefixed:
            raise ValueError
        if is_raw:
            prefix = ""
        for row in rows:
            matches = sources[source].get(row["sample"].removeprefix(prefix))
            if not matches:
                continue
            if len(matches) != 1:
                raise ValueError
            number = next(iter(matches))
            if number in joined or row["sample"] in by_sample:
                raise ValueError
            by_sample[row["sample"]] = number
            joined[number] = {
                "sex": row["sex"],
                "sex_confidence": row["sex_confidence"],
                "called_sites_only": row["called_sites_only"] == "true",
                "flagged_pairs": 0,
            }
            if is_superpopulation(population := row.get("superpopulation")):
                joined[number]["superpopulation"] = population
    if not joined:
        raise ValueError
    related_pairs = 0
    assessed_pairs = 0
    for row in _records(
        relatedness.pairs,
        {"sample_a", "sample_b", "relationship", "flagged", "relatedness"},
    ):
        first, second = by_sample.get(row["sample_a"]), by_sample.get(row["sample_b"])
        if first is None or second is None or first == second:
            continue
        relationship = row["relationship"]
        if relationship == "same person":
            raise UsageError(
                "Relatedness QC identifies duplicate participants in the cohort."
            )
        if not (
            relationship.startswith("uncertain:")
            or relationship == "too few shared sites"
        ):
            estimate = float(row["relatedness"] or "nan")
            if math.isfinite(estimate):
                assessed_pairs += 1
                related_pairs += estimate >= minimum
        if row["flagged"] == "true":
            for index in (first, second):
                count = joined[index]["flagged_pairs"]
                assert isinstance(count, int)
                joined[index]["flagged_pairs"] = count + 1
    if related_pairs:
        warn(
            "cohort_related_participants",
            f"{related_pairs:,} assessed cohort pair(s) meet the relatedness warning cutoff; no participants were removed.",
            pairs=related_pairs,
            assessed_pairs=assessed_pairs,
            min_relatedness=minimum,
        )
    total_pairs = len(participants) * (len(participants) - 1) // 2
    if assessed_pairs < total_pairs:
        warn(
            "cohort_relatedness_unassessed",
            f"Relatedness was not assessed for {total_pairs - assessed_pairs:,} cohort pair(s).",
            unassessed_pairs=total_pairs - assessed_pairs,
            assessed_pairs=assessed_pairs,
        )
    return joined


def join(
    cohort: Cohort, sample_names: Sequence[list[str]], min_relatedness: float
) -> list[dict[str, object]]:
    try:
        related = (
            _read_relatedness(
                cohort.relatedness, cohort.participants, sample_names, min_relatedness
            )
            if cohort.relatedness
            else {}
        )
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise UsageError(
            "Unusable or mismatched cohort relatedness result/tables."
        ) from error
    joined: list[dict[str, object]] = []
    panels = set()
    for index, (person, samples) in enumerate(
        zip(cohort.participants, sample_names, strict=True)
    ):
        ancestry = ancestry_join(person, index + 1, cohort.build, len(samples))
        if ancestry is not None:
            panels.add(ancestry[0])
        joined.append(
            {
                "id": person.label,
                "sample": person.sample,
                "variants": str(person.variants.path),
                "evidence": str(person.evidence.path),
                "alignment": str(person.alignment.path) if person.alignment else None,
                "ancestry": ancestry[1] if ancestry is not None else None,
                "contamination": _contamination(person, index + 1),
                "relatedness": related.get(index),
            }
        )
    if len(panels) > 1:
        raise UsageError("Cohort ancestry results have incompatible reference panels.")
    return joined
