"""WGS Extract's DeepVariant build without Docker (native/deepvariant/README.md).

``wgse-deepvariant`` runs DeepVariant 1.10.0 natively and calls the same
sites, genotypes and filters as Google's x86-64 image: the WGS model on Apple
Silicon with call_variants on the Metal GPU, the WGS and ONT_R104 models
on Linux x86-64 with call_variants on the CPU or, for ``--gpu``, an NVIDIA GPU
through CUDA, and the WGS model on Linux ARM64 and Windows x64 on the CPU.
``call small --caller deepvariant`` uses it when it is on PATH; its weights
(converted from Google's image) are a separate download whose folder the
``deepvariant_weights`` setting names. ``deepvariant_native = "off"`` in
config.toml keeps the Docker (or Parabricks) path instead (on Windows, which
has neither, DeepVariant is then refused). Neither is ever installed here, and
the weights are checked against their published hashes before every run. For
Windows they are converted on the user's computer (deepvariant_weights.py).
"""

from __future__ import annotations

__lazy_modules__ = ["psutil"]

import hashlib
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil

from wgsextract_cli.core.config import settings
from wgsextract_cli.core.native_support import is_arm64_docker_host, is_linux_arm64
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.utils import WGSExtractError

BINARY = "wgse-deepvariant"
PIXI_ENVIRONMENT = "deepvariant"
# The oldest usable build: 0.1.1 is the first Mac one that matches Google's
# calls on a whole genome (#647); 0.2.0 is the first Linux one, 0.4.1 the
# first Windows one (#1120).
MINIMUM_VERSION = {"darwin": (0, 1, 1), "linux": (0, 2, 0), "win32": (0, 4, 1)}
# The first Linux ARM64 build that passed every release check (#3021).
LINUX_ARM64_MINIMUM_VERSION = (0, 4, 2)
# The first build whose make_examples matches Google's for a model's reads:
# 0.3.0 phases ONT reads as Google's does (#739).
MODEL_MINIMUM_VERSION = {"ONT_R104": (0, 3, 0)}
HAPLOID_MINIMUM_VERSION = (0, 4, 0)
WEIGHTS_SETTING = "deepvariant_weights"
ENGINE_SETTING = "deepvariant_native"
ENGINE_CHOICES = ("auto", "off")
INSTALL_HINT = (
    "Install wgse-deepvariant (on a Mac a macos-deepvariant release on PATH; "
    "on Linux `pixi install -e deepvariant` with an NVIDIA driver, or the "
    "CPU-only linux-deepvariant package on PATH) and its weights, and set "
    "deepvariant_weights in config.toml to the weights folder: see "
    "native/deepvariant/README.md "
    "(https://github.com/WGSExtract/wgsextract-cli/blob/main/native/deepvariant/"
    "README.md#installing)."
)
WINDOWS_INSTALL_HINT = (
    "On Windows x64, DeepVariant needs the optional CPU-only wgse-deepvariant "
    "package, which has not been released yet: for now, build it on your "
    "computer from packaging/windows/recipes/wgse-deepvariant and put it on "
    "PATH. Then convert Google's WGS model with `wgsextract tools model "
    "deepvariant` and set deepvariant_weights in config.toml to the folder it "
    "wrote: see docs/windows.md "
    "(https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/windows.md"
    "#deepvariant-on-windows-x64)."
)
LINUX_ARM64_INSTALL_HINT = (
    "On Linux ARM64, the optional CPU-only wgse-deepvariant package has not "
    "been released yet: for now, build it on your computer from "
    "packaging/wgse-deepvariant, put it on PATH and set deepvariant_weights in "
    "config.toml to the weights folder from a linux-deepvariant release: see "
    "native/deepvariant/README.md "
    "(https://github.com/WGSExtract/wgsextract-cli/blob/main/native/deepvariant/"
    "README.md#linux-arm64-cpu-package). To use the Docker image instead, set "
    'deepvariant_native = "off".'
)
# The weights published with macos-deepvariant and linux-deepvariant releases
# (native/deepvariant/weights-sha256.txt, which the release builds check),
# by DeepVariant model: the big model's .dvw and the small model's layers.
WGS_WEIGHTS_SHA256 = {
    "wgs.dvw": "57fcefeaf230e7a795bb1fdbc275e5f02039f010de2ebcf8a9fde0cb9f006479",
    "wgs_small_weights/layer_0_bias.npy": (
        "a5b7d30e8983046c3fd6e40e2f10c10833fab80c756e7ea0dbc0ff53372b8627"
    ),
    "wgs_small_weights/layer_0_kernel.npy": (
        "ca6ff9b5e7ebaf4110e3052d4083bc46c2a9f3c717cb0b0c50bf0af5da2c18ee"
    ),
    "wgs_small_weights/layer_1_bias.npy": (
        "9d996fa6fdc2c5ea166cc989cad4b875a7d482d6d890750289f36aeed7f11df1"
    ),
    "wgs_small_weights/layer_1_kernel.npy": (
        "ac0e08a75c9e2bb64af8b0a9a541214d332e6628ee585356661392ed6bc3caa9"
    ),
    "wgs_small_weights/layer_2_bias.npy": (
        "f79e6f4c9bd45232f15ca4a1355b4e4d75ffc542deb1c376c1ca5152b553b093"
    ),
    "wgs_small_weights/layer_2_kernel.npy": (
        "6594ae0c241076db5c99b807a32915e1e46b82016ff181174e576eb2e2d59940"
    ),
}
ONT_R104_WEIGHTS_SHA256 = {
    "ont_r104.dvw": "e4c7b7c77b40d852ed947ce0943087ff54e0d18795a25ac229847776a78d08dc",
    "ont_r104_small_weights/layer_0_bias.npy": (
        "a2ffc8bf636a13354ab75cec2348825796f8ac71ad111304ccf0d6250bfbeedd"
    ),
    "ont_r104_small_weights/layer_0_kernel.npy": (
        "2bf558087ddc6237db19ebf08464ab3220304382ffa00c645e5eca3dd6345558"
    ),
    "ont_r104_small_weights/layer_1_bias.npy": (
        "2e5a288684b444464d0b024058bef29a4c32a57d90e663fbb1947b359f843bce"
    ),
    "ont_r104_small_weights/layer_1_kernel.npy": (
        "84288f1d4d0514bc1d6761fbdb6ca9193f6de67ac8a954dfe2deddd5caca09db"
    ),
    "ont_r104_small_weights/layer_2_bias.npy": (
        "b6df4ce725cdfe9c2e71abae45b0f06a675db96da2ca2d137486ad9793b70f7b"
    ),
    "ont_r104_small_weights/layer_2_kernel.npy": (
        "78fe4c8aeadfb23180abc2324597b3913702fbaa2aec800318c773154b4e50cd"
    ),
}
WEIGHTS_SHA256 = {"WGS": WGS_WEIGHTS_SHA256, "ONT_R104": ONT_R104_WEIGHTS_SHA256}
_VERSION = re.compile(r"^\S+ (\d+)\.(\d+)\.(\d+) ")


def models() -> tuple[str, ...]:
    """The DeepVariant models wgse-deepvariant is qualified for: WGS, and on
    Linux x86-64 ONT_R104 too (#739: its calls match Google's image on HG002
    ONT). The Mac's Metal call_variants and the Linux ARM64 and Windows builds
    haven't been checked against it on ONT examples."""
    return ("WGS",) if native_only() or is_linux_arm64() else tuple(WEIGHTS_SHA256)


def native_only() -> bool:
    """Whether wgse-deepvariant is the only DeepVariant for this system:
    Google's image needs an x86-64 Linux Docker engine. Linux ARM64 has a
    locally built image (docs/deepvariant-arm64.md)."""
    return sys.platform in ("darwin", "win32")


def refuse_pacbio(platform: str | None, *, custom_checkpoint: bool = False) -> None:
    """Refuse reads detected as PacBio (HiFi or CLR) when the installed build
    would use WGS for them. A custom checkpoint bypasses the native build."""
    if platform not in ("pacbio", "clr") or custom_checkpoint:
        return
    path = installed()
    if not path or not qualified(path, "WGS"):
        return
    kind = "PacBio CLR" if platform == "clr" else "PacBio"
    advice = (
        "DeepVariant has no model for CLR reads."
        if platform == "clr"
        else "Call HiFi reads with --pacbio and Google's image on x86-64 Linux."
    )
    raise WGSExtractError(
        f"These are {kind} reads, and {BINARY} would call them with its "
        f"short-read WGS model. {advice}"
    )


def install_hint() -> str:
    if is_linux_arm64():
        return LINUX_ARM64_INSTALL_HINT
    return WINDOWS_INSTALL_HINT if sys.platform == "win32" else INSTALL_HINT


@dataclass(frozen=True)
class NativeDeepVariant:
    """An installed wgse-deepvariant and its checked weights for one model."""

    path: str
    version: str
    weights: Path | None
    model_type: str = "WGS"
    # Linux: whether its ONNX Runtime has CUDA (the cuda129 package, not cpu).
    cuda: bool = False

    def require_haploid(self) -> None:
        """Refuse builds lacking likelihood recalibration and PAR-aware gVCF."""
        if tuple(map(int, self.version.split("."))) < HAPLOID_MINIMUM_VERSION:
            raise WGSExtractError(
                f"wgse-deepvariant {self.version} does not support this sex/PAR "
                "ploidy policy. Install wgse-deepvariant 0.4.0 or later for "
                "haploid chrX/Y/MT and diploid PAR calling. To upgrade the "
                "optional environment, rerun `pixi install -e deepvariant` "
                "from the updated WGS Extract checkout; replace any older "
                "wgse-deepvariant on PATH, which takes precedence. Or set "
                'deepvariant_native = "off" in config.toml to use Google\'s image.'
            )

    def _checked(self) -> Path:
        assert self.weights is not None, "weights not checked yet"
        return self.weights

    @property
    def checkpoint(self) -> Path:
        return self._checked() / f"{self.model_type.lower()}.dvw"

    @property
    def small_model(self) -> Path:
        return self._checked() / f"{self.model_type.lower()}_small_weights"

    def weight_files(self) -> dict[str, str]:
        """The weight files, by input role (for the step journal)."""
        return {
            f"weights:{name}": str(self._checked() / name)
            for name in WEIGHTS_SHA256[self.model_type]
        }


def default_batch_size() -> int:
    """call_variants' batch, as wgse-deepvariant picks it itself: on a Mac,
    for its memory (the GPU footprint is about 12 MiB an example); on Linux
    256, which needs about 3 GiB of an NVIDIA GPU's memory."""
    if sys.platform != "darwin":
        return 256
    gib = int(psutil.virtual_memory().total) >> 30
    return 128 if gib < 16 else 512 if gib < 32 else 1024 if gib < 64 else 2048


def installed() -> str | None:
    """wgse-deepvariant's path when it's on PATH of an Apple Silicon Mac, a
    Windows x64 or a Linux computer (with deepvariant_weights set), or
    there in its Pixi environment, and the deepvariant_native setting doesn't
    turn it off."""
    setting = str(settings.get(ENGINE_SETTING) or "auto").lower()
    if setting not in ENGINE_CHOICES:
        raise WGSExtractError(
            f"{ENGINE_SETTING} must be one of {', '.join(ENGINE_CHOICES)}, "
            f"not {setting!r}."
        )
    if setting == "off":
        return None
    if sys.platform == "darwin" and not is_arm64_docker_host():
        return None
    if sys.platform != "darwin" and (
        not (sys.platform.startswith("linux") or sys.platform == "win32")
        or not (platform.machine().lower() in {"x86_64", "amd64"} or is_linux_arm64())
        # Linux has a Docker image (and Parabricks): without the weights set,
        # an installed build isn't chosen.
        or not (native_only() or settings.get(WEIGHTS_SETTING))
    ):
        return None
    return shutil.which(BINARY) or (None if sys.platform == "darwin" else _pixi_build())


def _pixi_build() -> str | None:
    """wgse-deepvariant in the opt-in ``deepvariant`` Pixi environment
    (``pixi install -e deepvariant``), run by its path: its
    libraries load from the environment without activating it. Only a
    finished install counts: Pixi marks one with conda-meta/pixi."""
    from wgsextract_cli.core.pixi_tools import pixi_env_prefix

    prefix = pixi_env_prefix(PIXI_ENVIRONMENT)
    if not prefix or not (prefix / "conda-meta" / "pixi").is_file():
        return None
    if sys.platform == "win32":
        binary = prefix / "Library" / "bin" / f"{BINARY}.exe"
    else:
        binary = prefix / "bin" / BINARY
    return str(binary) if binary.is_file() and os.access(binary, os.X_OK) else None


def qualified(path: str, model_type: str) -> bool:
    """Whether the build at ``path`` calls ``model_type`` as Google's image
    does: a model it is qualified for (models()), in a version that has it."""
    if model_type not in models():
        return False
    version = _probe(path)[0]
    minimum = MODEL_MINIMUM_VERSION.get(model_type, (0, 0, 0))
    if version < minimum:
        logging.info(
            f"{BINARY} {'.'.join(map(str, version))} predates "
            f"{'.'.join(map(str, minimum))}, the first whose {model_type} calls "
            "match Google's; DeepVariant runs as without it."
        )
        return False
    return True


def _probe(path: str) -> tuple[tuple[int, ...], list[str]]:
    """The build's version and its --version lines."""
    from wgsextract_cli.core.operation_signals import checkpoint
    from wgsextract_cli.core.process_registry import run_captured_pipes

    try:
        probe = run_captured_pipes(
            [path, "--version"],
            timeout=30,
            checkpoint=checkpoint,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise WGSExtractError(f"{BINARY} ({path}) doesn't run: {e}") from e
    first = (probe.stdout or "").splitlines()[:1]
    match = _VERSION.match(first[0]) if first else None
    if probe.returncode or not match:
        raise WGSExtractError(
            f"{BINARY} ({path}) didn't report its version: "
            f"{(probe.stderr or probe.stdout or '').strip()[-300:]}"
        )
    return tuple(int(part) for part in match.groups()), (
        probe.stdout or ""
    ).splitlines()


def require(
    path: str, model_type: str = "WGS", *, weights: bool = True
) -> NativeDeepVariant:
    """The build at ``path`` with its weights for ``model_type`` (unless not
    ``weights``: the reads may choose another model); refuses an older build
    or weights that are missing or not the published ones."""
    version, lines = _probe(path)
    minimum = (
        LINUX_ARM64_MINIMUM_VERSION
        if is_linux_arm64()
        else MINIMUM_VERSION[sys.platform if native_only() else "linux"]
    )
    if version < minimum:
        raise WGSExtractError(
            f"{BINARY} {'.'.join(map(str, version))} is too old; "
            f"{'.'.join(map(str, minimum))} or later is needed. {install_hint()}"
        )
    # "native port — x86_64, Linux (call_variants: ONNX Runtime 1.31.1, CUDA or CPU)"
    cuda = len(lines) > 1 and "CUDA" in lines[1]
    return NativeDeepVariant(
        path,
        ".".join(map(str, version)),
        _checked_weights(model_type) if weights else None,
        model_type,
        cuda,
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with reference_read(path), path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def weights_evidence(model_type: str) -> dict[str, Any]:
    """The configured weights for ``model_type``: each published file's
    SHA-256 as found (None when missing) and as published, and ``verified``
    (True: all match; False: one is missing or differs; None: the
    deepvariant_weights setting is unset). Model-specific terms aren't
    recorded with the published weights (``terms`` unknown)."""
    from wgsextract_cli.core.readiness.model import terms

    configured = settings.get(WEIGHTS_SETTING)
    folder = Path(str(configured)).expanduser() if configured else None
    published = WEIGHTS_SHA256[model_type]
    found = {
        name: _sha256(folder / name) if folder and (folder / name).is_file() else None
        for name in published
    }
    return {
        "model_type": model_type,
        "setting": WEIGHTS_SETTING,
        "path": str(folder) if folder else None,
        "sha256": found,
        "published_sha256": dict(published),
        "verified": None if folder is None else found == published,
        "terms": terms(),
    }


def _checked_weights(model_type: str) -> Path:
    evidence = weights_evidence(model_type)
    configured = settings.get(WEIGHTS_SETTING)
    if evidence["verified"] is None:
        raise WGSExtractError(
            f"{BINARY} is on PATH but {WEIGHTS_SETTING} isn't set. {install_hint()}"
        )
    weights = Path(evidence["path"])
    for name, expected in evidence["published_sha256"].items():
        path = weights / name
        found = evidence["sha256"][name]
        if found is None:
            raise WGSExtractError(
                f"DeepVariant weight file {path} is missing ({WEIGHTS_SETTING} "
                f"= {configured}). {install_hint()}"
            )
        if found != expected:
            raise WGSExtractError(
                f"DeepVariant weight file {path} isn't the published one "
                f"(SHA-256 {found}, expected {expected}). {install_hint()}"
            )
    return weights
