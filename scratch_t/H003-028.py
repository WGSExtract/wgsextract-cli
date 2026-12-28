# tests/test_ancestry_reference_build.py
def test_regions_v2_counts_only_the_samples_in_the_genotype_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import numpy as np

    from scripts.ancestry_reference import regions

    base = tmp_path / "base.npz"
    base_sha = _npz(
        base,
        chrom_GRCh38=np.array([1], dtype=np.uint8),
        pos_GRCh38=np.array([10], dtype=np.int32),
    )
    v1 = tmp_path / "v1.npz"
    old = {"name": "Old", "region": "AFR", "populations": {"YRI": 5}}
    _npz(
        v1,
        P=np.array([[1]], np.uint16),
        info=np.array(json.dumps({"base_sha256": base_sha, "regions": [old]})),
    )
    present = [f"S{i}" for i in range(regions.MIN_PER_REGION)]
    aadr = regions.aadr
    monkeypatch.setattr(
        aadr, "eligible", lambda *_: ({"Somali": [*present, "absent"]}, Counter())
    )
    monkeypatch.setattr(aadr, "read_snp", lambda _: ({}, 1))
    monkeypatch.setattr(
        aadr, "shared_sites", lambda *_: (np.array([0]), np.array([0]), np.array([1]))
    )
    monkeypatch.setattr(aadr, "read_ind", lambda _: present)
    monkeypatch.setattr(
        aadr, "read_geno", lambda _, __, picked, *___: np.ones((len(picked), 1), np.int8)
    )
    monkeypatch.setattr(regions, "NEW_REGIONS", (("Horn", "AFR", ("Somali",)),))

    out = regions.build_regions_v2(base, v1, tmp_path, tmp_path / "sgdp", tmp_path)

    with np.load(out, allow_pickle=False) as data:
        info = json.loads(str(data["info"]))
    assert info["regions"][1]["populations"] == {"Somali": len(present)}
    assert info["training_samples"] == 5 + len(present)
