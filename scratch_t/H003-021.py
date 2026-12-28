# tests/test_ancestry_reference_build.py
@pytest.mark.parametrize("leftover", ["P", "Q", "short-Q", "complete"])
def test_train_reruns_a_partly_restored_fit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leftover: str
) -> None:
    from scripts.ancestry_reference import build

    sets, out = tmp_path / "sets", tmp_path / "adamixture" / "train"
    sets.mkdir()
    out.mkdir(parents=True)
    (sets / "train.bim").write_text("1 a 0 1 G A\n1 b 0 2 G A\n", encoding="utf-8")
    (sets / "train.fam").write_text("0 s0 0 0 0 0\n" * 3, encoding="utf-8")
    p_file, q_file = out / "train.7.P", out / "train.7.Q"
    row = " ".join(["0.1"] * 7) + "\n"
    if leftover != "Q":
        p_file.write_text(row * 2, encoding="utf-8")
    if leftover != "P":
        q_file.write_text(row * (1 if leftover == "short-Q" else 3), encoding="utf-8")
    fits: list[list[str]] = []

    def fit(argv: list[str], *, check: bool) -> None:
        fits.append(argv)
        p_file.write_text(row * 2, encoding="utf-8")
        q_file.write_text(row * 3, encoding="utf-8")

    monkeypatch.setattr(build.subprocess, "run", fit)
    build.train(tmp_path, [7], 1, ["train"])
    build.train(tmp_path, [7], 1, ["train"])

    assert len(fits) == (leftover != "complete")
