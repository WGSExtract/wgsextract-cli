"""Development-time schemas for the server's writer-used transport models."""

from http import HTTPStatus
from typing import Any, is_typeddict

from wgsextract_cli.core.output_schema import Shape, output_schema

from . import transport, transport_library_scan


def response(description: str, schema: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {
            "application/json": {"schema": {"$ref": f"#/components/schemas/{schema}"}}
        },
    }


def errors(*codes: int) -> dict[str, Any]:
    # Python 3.13 renamed the HTTP 413 phrase; keep the API document stable.
    return {
        str(code): response(
            "Content Too Large" if code == 413 else HTTPStatus(code).phrase, "Error"
        )
        for code in codes
    }


def response_schemas(*, ref_prefix: str = "#/components/schemas/") -> dict[str, object]:
    exact_requests = {
        "LibraryPersonCreate",
        "LibraryPersonUpdate",
        "LibraryConfirmation",
        "LibraryPersonRemove",
        "LibraryVisibility",
        "LibraryBatchVisibility",
        "LibraryPrimaryUpdate",
        "LibraryFileOriginUpdate",
        "LibraryOriginUpdate",
        "LibraryFileMove",
        "LibraryScanRequest",
        "LibraryImportRequest",
        "LibraryImportDecision",
    }
    exact_responses = {
        "LibraryScanFile",
        "LibraryScanProposal",
        "LibraryScanLimited",
        "LibraryScanResult",
        "LibraryQuickScan",
        "LibraryScanProgress",
        "LibraryImportItem",
        "DiskEstimate",
        "Diagnostic",
        "PublicDownloadTarget",
        "Estimate",
        "DownloadRerun",
        "OfflineRerun",
        "CoverageSummary",
        "CoverageChromosome",
        "LibrarySex",
        "CoverageOutcome",
        "CoverageBands",
        "CoverageBandRow",
        "Capabilities",
        "OperationDescription",
        "LibraryFile",
        "LibraryReadiness",
        "WorkingCopyView",
        "WorkingCopies",
        "WorkingCopyRemoved",
        "VariantPage",
    }
    models = {
        model: Shape(name, additional=name not in exact_requests | exact_responses)
        for module in (transport, transport_library_scan)
        for name, model in vars(module).items()
        if is_typeddict(model) and not name.endswith("Required")
    }
    components: dict[str, object] = {}
    for model, shape in models.items():
        document = output_schema(
            model,
            shapes=models,
            schema_id=f"urn:wgsextract:server:{shape.name}",
            title=shape.name,
            description="Server transport document.",
        )
        definitions = document.pop("$defs")
        for key in ("$schema", "$id", "title", "description"):
            document.pop(key)
        components[shape.name] = document
        if isinstance(definitions, dict):
            components.update(definitions)

    def relocate(value: object) -> object:
        if isinstance(value, dict):
            return {
                key: (
                    item.replace("#/$defs/", ref_prefix)
                    if key == "$ref" and isinstance(item, str)
                    else relocate(item)
                )
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [relocate(item) for item in value]
        return value

    return {name: relocate(value) for name, value in components.items()}
