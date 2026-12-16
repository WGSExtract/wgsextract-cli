"""Shared, typed consent for commands that can fetch missing public data."""

from dataclasses import dataclass

from ._params import Params, param


@dataclass(frozen=True, kw_only=True)
class DownloadParams(Params):
    download: bool | None = param(
        None,
        help="Allow public reference/model downloads (no sample data uploaded; "
        "docs/privacy.md). Default: allow_reference_downloads or off.",
        action="boolean_optional",
        config_key="allow_reference_downloads",
        writes=True,
        safe_value=False,
    )
