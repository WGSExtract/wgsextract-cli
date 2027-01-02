"""Provenance-aware publication for the typed fastp API, not the CLI route."""

import json
import logging
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import TypedDict

from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.operation_signals import Cancelled, checkpoint
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.result_card import publish, render_card
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.step_documents import FileIdentity
from wgsextract_cli.core.step_identity import file_drift, file_identity
from wgsextract_cli.core.utils import WGSExtractError


class FastpPublicationError(WGSExtractError):
    """The prior fastp generation must remain untouched."""


class FastpInput(TypedDict):
    path: str
    identity: FileIdentity | None


class FastpPublication:
    def __init__(self, staging: ExitStack) -> None:
        self.staging = staging
        self.files: dict[Path, Path] = {}
        self.inputs: list[FastpInput] = []

    def prepare(self, outdir: str, inputs: list[str]) -> str:
        self.inputs = self.identities(inputs)
        return self.staging.enter_context(
            tempfile.TemporaryDirectory(prefix="wgse_fastp_", dir=outdir)
        )

    @staticmethod
    def conflict(reason: str) -> FastpPublicationError:
        return FastpPublicationError(
            f"Cannot publish fastp results: {reason}; choose another output folder."
        )

    def identities(self, inputs: list[str]) -> list[FastpInput]:
        records: list[FastpInput] = []
        for path in inputs:
            try:
                identity: FileIdentity | None = file_identity(Path(path))
                if identity is not None and identity["fingerprint"] is None:
                    identity = None
            except (OSError, ValueError):
                # Streams and online-only files may still be readable by fastp.
                # Missing identity prevents replacement, not first publication.
                identity = None
            records.append({"path": str(absolute_path(path)), "identity": identity})
        return records

    def check(self, manifest: Path, targets: list[Path]) -> None:
        occupied = any(path.exists() or path.is_symlink() for path in targets)
        current = self.identities([record["path"] for record in self.inputs])
        if any(record["identity"] is None for record in (*self.inputs, *current)):
            if occupied:
                raise self.conflict("input digest cannot be verified")
            # No evidence that a post-read identity describes the bytes consumed
            # from a stream or hydrated placeholder: do not authorize a rerun.
            self.inputs = []
            return
        for old, new in zip(self.inputs, current, strict=True):
            assert old["identity"] is not None and new["identity"] is not None
            if reason := file_drift(old["identity"], new["identity"]):
                raise self.conflict(f"input {old['path']} {reason} during this run")
        if not occupied:
            return
        try:
            document = json.loads(manifest.read_text(encoding="utf-8"))
            if document["status"] != "ok" or document["command"] != "qc fastp":
                raise ValueError("not a successful fastp manifest")
            recorded = document["details"]["fastp_inputs"]
            if not isinstance(recorded, list) or len(recorded) != len(current):
                raise ValueError("input pair not recorded")
            for old, new in zip(recorded, current, strict=True):
                assert new["identity"] is not None
                if old["path"] != new["path"]:
                    raise self.conflict("existing results record different inputs")
                identity = old["identity"]
                if identity.get("digest") != new["identity"]["digest"]:
                    raise ValueError("input digest standard not recorded")
                if reason := file_drift(identity, new["identity"]):
                    raise self.conflict(f"recorded input {new['path']} {reason}")
            # The identity extension must agree with the manifest's input records.
            expected = {f"fastq_r{i}": row["path"] for i, row in enumerate(recorded, 1)}
            actual = {
                row["role"]: str(absolute_path(row["path"]))
                for row in document["inputs"]
            }
            if actual != expected:
                raise ValueError("input records disagree")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise self.conflict(
                f"existing manifest cannot verify its inputs ({exc})"
            ) from exc

    def publish(self, result: CommandResult, card: Path | None) -> None:
        try:
            if not self.files:
                try:
                    publish(result, card)
                except OSError as exc:
                    logging.warning(f"Could not write the result manifest: {exc}")
            elif result.status != "ok":
                # These names still belong to the preceding successful run.
                # In particular, don't write a failure under its manifest name.
                result.outputs.clear()
                result.manifest = None
            else:
                try:
                    self._publish_staged(result, card)
                except Exception as exc:
                    result.outputs.clear()
                    result.manifest = None
                    if isinstance(exc, (Cancelled, FastpPublicationError)):
                        raise
                    raise self.conflict(f"publication failed ({exc})") from exc
        finally:
            # execute removes empty default folders before the API's outer
            # staging scope exits, including on failure and cancellation.
            self.staging.close()

    def _publish_staged(self, result: CommandResult, card: Path | None) -> None:
        manifest = result.manifest_path()
        assert manifest is not None
        work = next(iter(self.files)).parent
        manifest.parent.mkdir(parents=True, exist_ok=True)
        staged_manifest = work / "result.manifest.json"
        staged_manifest.write_text(result.to_json(), encoding="utf-8", newline="\n")
        files = {staged_manifest: manifest, **self.files}
        if card is not None:
            card.parent.mkdir(parents=True, exist_ok=True)
            staged_card = work / "result.card.html"
            staged_card.write_text(
                render_card(result, manifest_name=manifest.name, folder=card.parent),
                encoding="utf-8",
                newline="\n",
            )
            files = {staged_card: card, **files}
        targets = list(files.values())

        def finalize() -> None:
            result.set_details({"fastp_inputs": self.inputs} if self.inputs else None)
            result.finalize()
            if publish(result, card) is None:
                raise self.conflict("the result manifest could not be published")

        publish_output_set(
            files,
            preflight=lambda: self.check(manifest, targets),
            finalize=finalize,
            checkpoint=checkpoint,
            allow_empty=True,
        )
