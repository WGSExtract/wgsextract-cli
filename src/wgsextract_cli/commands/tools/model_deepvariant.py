"""Convert Google's published DeepVariant WGS model for wgse-deepvariant."""

import hashlib
import logging
import tempfile
from pathlib import Path

from wgsextract_cli.api._specs.tools import ToolsModelDeepvariantParams
from wgsextract_cli.core.deepvariant_weights import SOURCES, convert
from wgsextract_cli.core.native_deepvariant import WGS_WEIGHTS_SHA256
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import UsageError, WGSExtractError


def run_convert(params: ToolsModelDeepvariantParams) -> None:
    source = Path(expand_path(params.source)).absolute()
    output = Path(expand_path(params.output)).absolute()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise UsageError(f"--output must be a new or empty folder: {output}")
    _check_source(source)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=output.parent, prefix=".wgse_weights_"
    ) as work:
        staged = Path(work, "weights")
        staged.mkdir()
        convert(source, staged)
        for name, expected in WGS_WEIGHTS_SHA256.items():
            actual = _sha256(staged / name)
            if actual != expected:
                raise WGSExtractError(
                    f"The converted {name} has SHA-256 {actual}, not the expected "
                    f"{expected}. No weights were written."
                )
        if output.exists():
            output.rmdir()
        staged.replace(output)
    result = current_result()
    result.add_output(output, "deepvariant_weights")
    result.add_metrics(
        **{
            f"{name.replace('.', '_').replace('-', '_')}_sha256": file.sha256
            for name, file in SOURCES.items()
        }
    )
    logging.info(
        "The weights match the qualified DeepVariant 1.10.0 WGS model. To call "
        f"with them, set this in config.toml: deepvariant_weights = '{output}'"
    )


def _check_source(source: Path) -> None:
    """Refuse missing or changed inputs before converting anything."""
    missing = [name for name in SOURCES if not (source / name).is_file()]
    if missing:
        raise WGSExtractError(
            f"{source} doesn't have Google's DeepVariant 1.10.0 WGS model. "
            "Download into it: " + ", ".join(SOURCES[name].url for name in missing)
        )
    for name, expected in SOURCES.items():
        path = source / name
        # The size tells a cut-off download without hashing it.
        if path.stat().st_size != expected.size:
            raise WGSExtractError(
                f"{path} has {path.stat().st_size:,} bytes, not {expected.size:,}. "
                f"Download it again: {expected.url}"
            )
        actual = _sha256(path)
        if actual != expected.sha256:
            raise WGSExtractError(
                f"{path} isn't Google's DeepVariant 1.10.0 file (SHA-256 {actual}, "
                f"expected {expected.sha256}). Download it again: {expected.url}"
            )


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
