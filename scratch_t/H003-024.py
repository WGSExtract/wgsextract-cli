# tests/test_ancestry_reference_build.py
def test_dense_waits_for_view_when_query_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import numpy as np

    from scripts.ancestry_reference import dense

    scripts = {
        "view": "import sys\nwhile True: sys.stdout.buffer.write(b'x' * 65536)",
        "query": "import sys; sys.stdin.buffer.read(1); sys.exit(3)",
    }
    popen = subprocess.Popen
    children: dict[str, subprocess.Popen[bytes]] = {}

    def start(argv: list[str], **options: Any) -> subprocess.Popen[bytes]:
        children[argv[1]] = popen([sys.executable, "-c", scripts[argv[1]]], **options)
        return children[argv[1]]

    monkeypatch.setattr(dense.subprocess, "Popen", start)
    try:
        with pytest.raises(SystemExit, match="bcftools failed"):
            dense.chromosome(
                tmp_path / "chr1.bcf", 1, np.array([1]), ["s0"], np.array([0, 0])
            )
        assert children["view"].returncode is not None
    finally:
        for child in children.values():
            child.kill()
            child.wait()
