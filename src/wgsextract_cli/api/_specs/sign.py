"""Parameter declarations for the sign API and command runners."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.paths import absolute_path, append_suffix
from wgsextract_cli.core.results import manifest_path_for
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .._params import Params, param, with_config_defaults
from .._shared import outdir_param, threads_param

MANIFEST_NAME = "SHA256SUMS"


@dataclass(frozen=True, kw_only=True)
class SignCreateParams(Params):
    """Write a checksum manifest of ``paths``, signed when a key is given."""

    COMMAND = "sign create"

    paths: tuple[Path, ...] = param(
        help="Files or directories to sign.",
        doc="Files, or folders whose files (recursively) to list.",
        metavar="PATH",
        path="file",
        positional=True,
    )
    output: Path | None = param(
        None,
        help=f"Manifest path. Defaults to <outdir>/{MANIFEST_NAME}, or "
        "SHA256SUMS in the inputs' common directory.",
        path="file",
    )
    key: Path | None = param(
        None,
        help="OpenSSH private key (or public key held by ssh-agent) to sign "
        "with. Defaults to the signing_key setting; without either, only "
        "the checksum manifest is written.",
        doc="OpenSSH private key (or public key held by ssh-agent) to sign "
        "with (default: config signing_key; with neither, the manifest is not "
        "signed). Never taken from a server request.",
        path="file",
        local_only=True,
    )
    outdir: Path | None = outdir_param("the inputs' common folder")
    threads: int | None = threads_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.paths:
            raise UsageError("Name at least one file or directory to sign.")

    def write_folders(self) -> Iterator[Path]:
        if self.output is not None:
            yield self.output.parent
        elif with_config_defaults(self).outdir is None:
            # Not the outdir the server locks anyway: the inputs' common folder.
            try:
                yield manifest_path(self).parent
            except WGSExtractError:
                pass  # inputs on different drives; the job fails before writing

    def implied_paths(self) -> Iterator[tuple[str, Path]]:
        try:
            manifest = manifest_path(self)
        except WGSExtractError:
            return  # the command fails before writing
        yield "manifest", manifest
        yield "signature", append_suffix(manifest, ".sig")
        yield "result manifest", manifest_path_for(manifest)


@dataclass(frozen=True, kw_only=True)
class SignVerifyParams(Params):
    """Check a checksum manifest's signature and every file it lists. With
    neither ``public_key`` nor ``allowed_signers``, a signature is only
    checked to be intact (a warning says it was not checked against a trusted
    key); with no signature file, only the hashes are checked."""

    COMMAND = "sign verify"

    manifest: Path = param(
        help=f"{MANIFEST_NAME} manifest to verify.",
        metavar="manifest",
        path="file",
        positional=True,
    )
    signature: Path | None = param(
        None,
        help="Signature file. Defaults to <manifest>.sig.",
        path="file",
    )
    public_key: Path | None = param(
        None,
        help="The signer's OpenSSH public key.",
        path="file",
        exclusive="trust",
    )
    allowed_signers: Path | None = param(
        None,
        help="OpenSSH allowed_signers file (needs --identity).",
        path="file",
        exclusive="trust",
    )
    identity: str | None = param(None, help="Signer identity in --allowed-signers.")
    threads: int | None = threads_param()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.public_key is not None and self.allowed_signers is not None:
            raise UsageError("Give --public-key or --allowed-signers, not both.")


def manifest_path(params: SignCreateParams) -> Path:
    """Where ``sign create`` writes its manifest."""
    if params.output:
        return absolute_path(params.output)
    if params.outdir:
        return absolute_path(Path(params.outdir) / MANIFEST_NAME)
    parents = [
        absolute_path(p if p.is_dir() else p.parent) for p in map(Path, params.paths)
    ]
    common = parents[0]
    for parent in parents[1:]:
        if not parent.is_relative_to(common.anchor):
            raise WGSExtractError(
                "Inputs on different drives need --output or --outdir."
            )
        while not parent.is_relative_to(common):
            common = common.parent
    return common / MANIFEST_NAME
