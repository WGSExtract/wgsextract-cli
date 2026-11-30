"""Read-only input contracts for the microarray domain."""

from pathlib import Path
from typing import Protocol


class QualityOptions(Protocol):
    @property
    def min_gq(self) -> int | None: ...
    @property
    def min_dp(self) -> int | None: ...
    @property
    def assume_hom_ref(self) -> bool | None: ...
    @property
    def exclude_filtered(self) -> bool | None: ...
    @property
    def call_reasons(self) -> bool | None: ...


class IdentityOptions(Protocol):
    @property
    def strand_ambiguous(self) -> str | None: ...
    @property
    def resolve_rsids(self) -> bool | None: ...


class ManifestOptions(Protocol):
    @property
    def formats(self) -> str: ...
    @property
    def indel_manifest(self) -> tuple[str, ...]: ...


class CallOptions(IdentityOptions, QualityOptions, Protocol):
    pass


class IndelOptions(CallOptions, Protocol):
    @property
    def input(self) -> Path: ...
    @property
    def region(self) -> str | None: ...


class QuirksOptions(Protocol):
    @property
    def quirks(self) -> str | None: ...
