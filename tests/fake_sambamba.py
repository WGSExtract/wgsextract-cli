"""A PATH shim that writes partial output and exits like a crashed sambamba."""

import os
import sys


def fake_sambamba(
    tmp_path, monkeypatch, finish: str, *, subcommand: str = "sort", before: str = ""
) -> None:
    fake = tmp_path / "sambamba"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, resource, signal, sys, time\n"
        "from pathlib import Path\n"
        "resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n"
        "command = sys.argv[1]\n"
        # The legacy generator also indexes the BAM after converting it.
        f"if {subcommand!r} == 'view' and command == 'index':\n"
        "    os.execvp('samtools', ['samtools', 'index', '-@', *sys.argv[3:]])\n"
        f"assert command == {subcommand!r}\n" + before + "if command == 'index':\n"
        "    output = Path(sys.argv[5] if len(sys.argv) == 6 else sys.argv[4] + '.bai')\n"
        "    output.write_bytes(b'partial index')\n"
        "else:\n"
        "    if command == 'sort':\n"
        "        sys.stdin.buffer.read()\n"
        "    output = Path(sys.argv[sys.argv.index('-o') + 1])\n"
        "    output.write_bytes(b'partial BAM')\n"
        "    if command == 'sort':\n"
        "        Path(str(output) + '.bai').write_bytes(b'partial index')\n" + finish,
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
