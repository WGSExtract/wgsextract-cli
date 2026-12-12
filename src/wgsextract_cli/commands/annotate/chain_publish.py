import json
import shutil
import subprocess
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.commands.annotate.chain_scope import vcf_indexes
from wgsextract_cli.commands.annotate.gtex import (
    input_generations,
    record_sidecar_source,
    write_sidecar,
)
from wgsextract_cli.core import gtex_data, read_scope, stop
from wgsextract_cli.core.artifacts import ended_as
from wgsextract_cli.core.atomic_output import atomic_output, publish_output_set
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.gtex_matches import GtexQueryError
from wgsextract_cli.core.paths import file_generation
from wgsextract_cli.core.result_files import FULL_FINGERPRINT_LIMIT
from wgsextract_cli.core.results import (
    SCHEMA_ID,
    FileRecord,
    current_result,
    manifest_path_for,
    warn,
)
from wgsextract_cli.core.steps import Step, StepJournal
from wgsextract_cli.core.utils import WGSExtractError, run_command


class GtexAnnotationError(WGSExtractError):
    """Track processing failed, rather than publication of the chain."""


@contextmanager
def _gtex_errors(recoverable: bool) -> Iterator[None]:
    try:
        yield
    except OnlineOnlyError:
        raise
    except (WGSExtractError, subprocess.CalledProcessError) as error:
        if (
            not recoverable
            or isinstance(error, gtex_data.GtexPathError)
            or ended_as(error) == "cancelled"
        ):
            raise
        if isinstance(error, (GtexQueryError, subprocess.CalledProcessError)):
            stop.propagate_child_stop(error.returncode)
        raise GtexAnnotationError(str(error)) from error


def publish_chain(
    source: str,
    input_file: str,
    final: Path,
    table: Path | None,
    sidecar: Path,
    *,
    pairs: str | None = None,
    reference: str | Path | None = None,
    checkpoint: Callable[[], None] | None = None,
    recoverable: bool = False,
    retire_gtex: bool = False,
) -> dict[str, int]:
    with (
        TemporaryDirectory(prefix=".chain-publish-", dir=final.parent) as stage,
        ExitStack() as outputs,
    ):
        vcf = Path(stage, final.name)
        if source == input_file:
            # With only GTEx selected there may be no compressed VCF step.
            run_command(["bcftools", "view", "--no-version", "-Oz", "-o", vcf, source])
            run_command(["tabix", "-p", "vcf", vcf])
        else:
            shutil.copy2(source, vcf)
            for ext in (".tbi", ".csi"):
                if Path(source + ext).exists():
                    shutil.copy2(source + ext, str(vcf) + ext)
        metrics = {}
        if table is not None:
            tsv = outputs.enter_context(atomic_output(sidecar, retire_indexes=False))
            with _gtex_errors(recoverable):
                metrics = write_sidecar(
                    str(vcf),
                    table,
                    Path(tsv),
                    sidecar,
                    pairs,
                    reference=reference,
                )
        indexes = {
            Path(str(vcf) + ext): Path(str(final) + ext) for ext in (".tbi", ".csi")
        }
        files = {src: dst for src, dst in indexes.items() if src.exists()}
        files[vcf] = final
        generation = _owned_sidecar(final, sidecar) if retire_gtex else None
        if (
            retire_gtex
            and generation is None
            and read_scope.may_follow(sidecar)
            and sidecar.exists()
        ):
            warn(
                "stale_gtex_sidecar",
                "Kept an unverified GTEx sidecar; it is not an output of this run.",
                path=str(sidecar),
            )

        def verify_retirement() -> None:
            if checkpoint is not None:
                checkpoint()
            if not read_scope.may_follow(sidecar) or (
                sidecar.is_symlink() or file_generation(sidecar) != generation
            ):
                raise WGSExtractError(
                    "The previous GTEx sidecar changed during publication."
                )

        publish_output_set(
            files,
            retire=[*indexes.values(), *([sidecar] if generation is not None else [])],
            checkpoint=verify_retirement if generation is not None else checkpoint,
            finalize=outputs.close if table is not None else None,
        )
    return metrics


def _owned_sidecar(final: Path, sidecar: Path) -> tuple[int, int, int, int, int] | None:
    """Only retire a sidecar the previous chain recorded and that is unchanged."""
    if (
        not read_scope.may_follow(sidecar)
        or sidecar.is_symlink()
        or not sidecar.is_file()
    ):
        return None
    try:
        generation = file_generation(sidecar)
    except OSError:
        return None
    role = "gtex_eqtl_associations"
    record = FileRecord.describe(sidecar, role)
    if (
        record.fingerprint is None
        or record.size_bytes is None
        or record.size_bytes > FULL_FINGERPRINT_LIMIT
    ):
        return None
    for path in (manifest_path_for(sidecar), manifest_path_for(final)):
        if not read_scope.may_follow(path) or not path.is_file():
            continue
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not (
            isinstance(manifest, dict)
            and manifest.get("schema") == SCHEMA_ID
            and manifest.get("command") == "annotate chain"
            and manifest.get("status") == "ok"
            and isinstance(manifest.get("outputs"), list)
        ):
            continue
        if any(
            isinstance(output, dict)
            and output.get("path") == record.path
            and output.get("role") == role
            and output.get("mtime") == record.mtime
            and output.get("fingerprint") == record.fingerprint
            for output in manifest["outputs"]
        ):
            return generation
    return None


def publish_gtex(
    journal: StepJournal,
    source: str,
    input_file: str,
    final: Path,
    table: Path,
    sidecar: Path,
    protect_sidecar: Callable[[], None],
    pairs: str | None,
    *,
    recoverable: bool,
    reference: str | Path | None = None,
) -> None:
    source_indexes = vcf_indexes(source) if source != input_file else ()
    inputs: dict[str, str | Path] = {
        "vcf": source,
        "track": table,
        "track_provenance": gtex_data.receipt_path(table),
        **{f"index:{p.name}": p for p in source_indexes},
    }
    if reference is not None and Path(reference).is_file():
        inputs["reference"] = reference
    generations = input_generations(inputs)

    def unchanged() -> None:
        protect_sidecar()
        if input_generations(inputs) != generations:
            raise WGSExtractError(
                "A GTEx chain input changed during annotation. Rerun the chain."
            )

    decision = journal.decide(
        Step(
            "gtex",
            inputs=inputs,
            # Journal completion re-reads paths; key reuse to the generation we used.
            params={"input_generations": generations},
            outputs=[final, sidecar],
            tools=["bcftools", "tabix"],
        )
    )
    if journal.dry_run:
        return
    if decision.run:
        # A retry must not remove previous outputs before their replacements exist.
        with journal.running(decision, keep_partial=True) as handle:
            handle.metrics.update(
                publish_chain(
                    source,
                    input_file,
                    final,
                    table,
                    sidecar,
                    pairs=pairs,
                    reference=reference,
                    checkpoint=unchanged,
                    recoverable=recoverable,
                )
            )
            for path in vcf_indexes(str(final)):
                handle.add_output(path)
    else:
        with (
            _gtex_errors(recoverable),
            gtex_data.open_track(
                table, pairs=pairs, verify=True, cancel=cancel_event()
            ) as (_, provenance),
        ):
            pass
        unchanged()
        record_sidecar_source(
            table,
            provenance,
            {
                key: value
                for key, value in decision.metrics.items()
                if key.startswith("gtex_") and isinstance(value, int)
            },
            pairs,
        )
    current_result().add_output(sidecar, "gtex_eqtl_associations")
