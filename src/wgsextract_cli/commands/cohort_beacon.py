"""Write a static, aggregate-only GA4GH Beacon v2 resultset."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.api._specs.cohort import CohortExportBeaconParams
from wgsextract_cli.commands.cohort import CohortAnalysis, Disclosure
from wgsextract_cli.commands.cohort_counts import CohortRow
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.builds import display_build
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.policy import beacon_sensitive_warning, cohort_disclosure_policy

_VERSION = "v2.2.0"
_MODEL = (
    "https://raw.githubusercontent.com/ga4gh/beacon/"
    "c6558bf2e6494df3905f7b2df66e903dfe509500/"
    "models/json/beacon-v2-default-model/genomicVariations/defaultSchema.json"
)


def _sequence_ids(path: Path, lengths: dict[str, int]) -> dict[str, str]:
    """VRS identifiers describe exact reference sequences, not contig aliases."""
    identifiers: dict[str, str] = {}
    pending = dict(lengths)
    name = None
    digest = hashlib.sha512()
    length = 0

    def finish() -> None:
        if name is None:
            return
        if length != pending.pop(name):
            raise UsageError("The reference sequence disagrees with its FASTA index.")
        token = base64.urlsafe_b64encode(digest.digest()[:24]).decode("ascii")
        identifiers[name] = f"ga4gh:SQ.{token}"

    with path.open("rb") as stream:
        for line in stream:
            if line.startswith(b">"):
                checkpoint()
                finish()
                if not pending:
                    break
                name = line[1:].split(None, 1)[0].decode("utf-8")
                if name not in pending:
                    name = None
                    continue
                digest = hashlib.sha512()
                length = 0
            elif name is not None:
                bases = line.rstrip().upper()
                digest.update(bases)
                length += len(bases)
        else:
            finish()
    if pending:
        raise UsageError("The reference sequence disagrees with its FASTA index.")
    return identifiers


def _allele(row: CohortRow, sequence_id: str) -> dict[str, object]:
    return {
        "variantInternalId": f"{sequence_id}:{row.chrom}:{row.pos}:{row.ref}:{row.alt}",
        "variation": {
            "variantType": "SNP",
            "referenceBases": row.ref,
            "alternateBases": row.alt,
            "location": {
                "type": "SequenceLocation",
                "sequence_id": sequence_id,
                "interval": {
                    "type": "SequenceInterval",
                    "start": {"type": "Number", "value": row.pos - 1},
                    "end": {"type": "Number", "value": row.pos},
                },
            },
        },
        "frequencyInPopulations": [
            {
                "source": "WGS Extract",
                "sourceReference": "https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/cohort.md",
                "frequencies": [
                    {"population": "all", "alleleFrequency": row.af},
                ],
            }
        ],
        "info": {
            "referenceName": row.chrom,
            "alleleCount": row.ac,
            "alleleNumber": row.an,
        },
    }


def _write_header(stream: TextIO, build: str) -> None:
    schemas = [{"entityType": "genomicVariation", "schema": _MODEL}]
    stream.write('{"meta":')
    json.dump(
        {
            "apiVersion": _VERSION,
            "beaconId": "urn:wgsextract:local-cohort-export",
            "returnedSchemas": schemas,
            "returnedGranularity": "record",
            "receivedRequestSummary": {
                "apiVersion": _VERSION,
                "requestedSchemas": schemas,
                "requestedGranularity": "record",
                "pagination": {"skip": 0, "limit": 0},
            },
        },
        stream,
    )
    stream.write(',"info":')
    json.dump({"assemblyId": display_build(build)}, stream)
    stream.write(
        ',"responseSummary":{"exists":true},"response":{"resultSets":'
        '[{"id":"local","setType":"dataset","exists":true,"results":[\n'
    )


def run_export_beacon(params: CohortExportBeaconParams) -> None:
    analysis = CohortAnalysis.load(params)
    disclosure = Disclosure.from_params(params, analysis.cohort)
    disclosure_policy = cohort_disclosure_policy()
    if (
        disclosure_policy.beacon_refuse_below_minimums
        and disclosure.samples < disclosure.min_samples
    ):
        raise UsageError(
            "Beacon export refused: cohort size is below the disclosure minimum."
        )
    stem = analysis.outdir / "cohort.beacon"
    output = analysis.outdir / "cohort.beacon.json"
    analysis.check_targets(stem, [output])
    verify_dependencies(["bcftools"])

    count = 0
    analysis.outdir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=analysis.outdir, prefix=".wgse_beacon_") as work:
        staged = Path(work) / output.name
        with analysis.prepare() as scan:
            ids = _sequence_ids(
                analysis.cohort.reference.path,
                {chrom: scan.lengths[chrom] for chrom in scan.scope},
            )
            fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                _write_header(stream, analysis.cohort.build)
                for row in scan.rows():
                    if not disclosure.allows(row):
                        continue
                    if count:
                        stream.write(",\n")
                    json.dump(
                        _allele(row, ids[row.chrom]),
                        stream,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                    count += 1
                if not count:
                    raise UsageError(
                        "Beacon export refused: no variants meet the disclosure minimums in the selected scope."
                    )
                stream.write("\n]}]}}\n")
        publish_output_set(
            {staged: output},
            checkpoint=checkpoint,
            finalize=checkpoint,
            preserve_permissions=False,
        )

    result = current_result()
    result.set_manifest_stem(stem)
    result.add_output(
        output, "cohort_beacon_export", kind="json", metrics={"rows": count}
    )
    result.add_metrics(
        rows=count,
        beacon_api_version=_VERSION,
        min_samples=disclosure.min_samples,
        min_allele_count=disclosure.min_allele_count,
        min_carriers=disclosure.min_carriers,
        min_relatedness=analysis.min_relatedness,
        min_depth=params.min_depth,
        min_gq=params.min_gq,
    )
    warn("cohort_sensitive_export", beacon_sensitive_warning())
    human_output(f"{count:,} released Beacon allele rows: {output}")
