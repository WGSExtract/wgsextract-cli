"""Test stand-ins for gpu."""

import json
from pathlib import Path

from tests.fake_tool_launchers import python_tool


def fake_image_torch(bindir: Path, cuda: bool = True) -> None:
    """A ``python`` in an image's ``bindir`` whose PyTorch reports CUDA when
    ``cuda`` and the container was started with ``--gpus`` (FakeDocker)."""
    python_tool(bindir, "python", (
        "import os, sys\n"
        "if 'torch.cuda.is_available()' not in ' '.join(sys.argv):\n"
        "    sys.exit('fake image python: unexpected script')\n"
        f"print({cuda!r} and bool(os.environ.get('FAKE_GPUS')))\n"
    ))  # fmt: skip


_FAKE_NVIDIA_SMI = r"""
import json, sys

if any(a.startswith("--query-gpu=") for a in sys.argv):
    with open(GPUS) as source:
        gpus = json.load(source)
    if isinstance(gpus, str):
        sys.exit(gpus)
    if "--query-gpu=driver_version" in sys.argv:
        print("\n".join("550.54.14" for _ in gpus))
        sys.exit(0)
    for i, g in enumerate(gpus):
        if g is None:
            print(f"{i}, NVIDIA GB10, [N/A], [N/A]")
        else:
            print(f"{i}, NVIDIA GeForce RTX 3090, {g['total']}, {g['total'] - g['used']}")
else:
    print("NVIDIA-SMI (fake)")
"""


def fake_nvidia_smi(bindir: Path, gpus: Path) -> None:
    """An ``nvidia-smi`` in ``bindir`` that reports the GPUs ``set_gpus``
    wrote to ``gpus``."""
    python_tool(bindir, "nvidia-smi", f"GPUS = {str(gpus)!r}\n" + _FAKE_NVIDIA_SMI)


def set_gpus(path: Path, *gpus: tuple[int, int] | None, error: str = "") -> None:
    """GPUs as (total, used) MiB, or None for one that reports its memory
    as [N/A]; an RTX 3090 with nothing else on it. With ``error``,
    nvidia-smi fails with that message, as with a broken driver."""
    path.parent.mkdir(parents=True, exist_ok=True)
    gpu_list = [None if g is None else {"total": g[0], "used": g[1]} for g in gpus]
    path.write_text(json.dumps(error or gpu_list), encoding="utf-8")
