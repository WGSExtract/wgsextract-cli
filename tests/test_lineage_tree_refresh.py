import argparse
import hashlib
import io
import json
import subprocess
import urllib.request
import zipfile
from pathlib import Path

import pytest

from scripts import check_lineage_trees as check
from scripts import lineage_refresh_inputs as inputs
from scripts.build_yfull_tree import ROOT_KEY, write_pack
from scripts.refresh_lineage_trees import (
    file_pin,
    parse_args,
    stage,
    stage_mt,
    stage_y,
    write_json,
)


def test_offline_lists_pins_without_fetching(monkeypatch, capsys):
    def upstream(tree):
        pytest.fail(f"Offline check fetched {tree}")

    monkeypatch.setattr(check, "request_metadata", upstream)
    assert check.check(online=False) == 0
    result = capsys.readouterr().out
    assert "Offline:" in result
    assert "yfull:" in result
    assert "theytree: v0.0.26 (CC BY 4.0; check-only)" in result
    assert "mitotree-rcrs:" in result


def test_online_compares_numeric_versions_and_reports_failed_checks(
    monkeypatch, capsys
):
    def upstream(tree):
        if tree == "yfull":
            return "14.10.00", "https://example.org/tree", None
        if tree == "mitotree-rcrs":
            raise OSError("network unavailable")
        pin = check.read_pins(check.MT_PINS)["trees"][tree]
        return pin["version"], pin["url"], pin["sha256"]

    monkeypatch.setattr(check, "upstream", upstream)

    def zenodo(url):
        assert url == "https://zenodo.org/api/records/23127326/versions/latest"
        return json.dumps(
            {
                "id": 23127326,
                "metadata": {"license": {"id": "cc-by-4.0"}},
                "files": [{"key": "theytree_com_ysnp_data_v0.0.24_20261004.zip"}],
            }
        ).encode()

    monkeypatch.setattr(check, "request_metadata", zenodo)
    assert check.check(online=True) == 1
    result = capsys.readouterr().out
    assert "14.10.00 (update available)" in result
    assert "check failed: network unavailable" in result
    assert "phylotree-rcrs:" in result
    assert "theytree: v0.0.26 -> no declared version; check-only" in result


def make_zip(path: Path, tree: str, *, extra: str | None = None) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("tree.xml", f"<phylotree>{tree}</phylotree>")
        archive.writestr("tree.yaml", "tree: tree.xml")
        archive.writestr("weights.txt", "42G\t1")
        if extra:
            archive.writestr(extra, "")


def test_mt_stage_keeps_original_zip_and_detects_changed_branch(tmp_path):
    old, new = tmp_path / "old.zip", tmp_path / "new.zip"
    make_zip(
        old, '<haplogroup name="A"><details><poly>42G</poly></details></haplogroup>'
    )
    make_zip(
        new,
        '<haplogroup name="A"><details><poly>42T</poly></details>'
        '<haplogroup name="A1"/></haplogroup>',
    )
    pin = {"version": "2026.05.06", "license": "CC-BY-NC-ND-4.0", **file_pin(old)}
    args = argparse.Namespace(
        previous=old,
        archive=new,
        tree="mitotree-rcrs",
        version="2026.12.01",
        sha256=file_pin(new)["sha256"],
    )
    out = tmp_path / "stage"
    out.mkdir()
    result = stage_mt(args, out, pin)
    assert (out / "mitotree-rcrs-2026.12.01.zip").read_bytes() == new.read_bytes()
    assert result["entry"]["license"] == pin["license"]
    assert result["entry"]["url"].startswith("https://github.com/genebygene/mitotree/")
    assert result["changes"]["added"]["examples"] == ["A1"]
    assert result["changes"]["changed"]["examples"] == ["A"]


@pytest.mark.parametrize("damage", ["unexpected member", "changed pinned bytes"])
def test_mt_stage_rejects_unexpected_archive(tmp_path, damage):
    old, new = tmp_path / "old.zip", tmp_path / "new.zip"
    tree = '<haplogroup name="A"/>'
    make_zip(old, tree)
    make_zip(
        new,
        tree + '<haplogroup name="B"/>',
        extra="../weights.txt" if damage == "unexpected member" else None,
    )
    pin = {"version": "1.0", **file_pin(old)}
    version = "1.1" if damage == "unexpected member" else "1.0"
    args = argparse.Namespace(
        previous=old,
        archive=new,
        tree="phylotree-fu-rcrs",
        version=version,
        sha256=file_pin(new)["sha256"],
    )
    with pytest.raises(ValueError, match="ZIP member|SHA-256"):
        stage_mt(args, tmp_path, pin)


@pytest.mark.parametrize("damage", [None, "licence", "asset", "missing digest"])
def test_online_mt_verifies_release_and_reports_only_unambiguous_renames(
    tmp_path, monkeypatch, damage
):
    old, new = tmp_path / "old.zip", tmp_path / "new.zip"
    # A and B share the same variants in both versions, so neither can be
    # identified as a rename. Markerless F/G do not provide rename evidence.
    make_zip(
        old,
        '<haplogroup name="R">'
        '<haplogroup name="A"><details><poly>1A</poly></details></haplogroup>'
        '<haplogroup name="B"><details><poly>1A</poly></details></haplogroup>'
        '<haplogroup name="C"><details><poly>2G</poly></details></haplogroup>'
        '<haplogroup name="F"/></haplogroup>',
    )
    make_zip(
        new,
        '<haplogroup name="R">'
        '<haplogroup name="X"><details><poly>1A</poly></details></haplogroup>'
        '<haplogroup name="B"><details><poly>1A</poly></details></haplogroup>'
        '<haplogroup name="D"><details><poly>2G</poly></details></haplogroup>'
        '<haplogroup name="E"/><haplogroup name="G"/></haplogroup>',
    )
    tree = "mitotree-rcrs"
    repo = "genebygene/mitotree"
    api = f"https://api.github.com/repos/{repo}"
    revision = "a" * 40
    licence = b"Reviewed fixture terms\n"
    version = "2026.12.01"
    old_version = "2026.05.06"
    url = check.mt_asset_url(tree, version)
    old_url = check.mt_asset_url(tree, old_version)
    digest = file_pin(new)["sha256"]
    asset = {"browser_download_url": url}
    if damage != "missing digest":
        asset["digest"] = "sha256:" + digest
    calls = []

    def urlopen(request, *, timeout):
        requested = (
            request.full_url if isinstance(request, urllib.request.Request) else request
        )
        calls.append(requested)
        responses = {
            f"{api}/releases/tags/{version}": json.dumps(
                {"tag_name": version, "assets": [asset]}
            ).encode(),
            f"{api}/commits/{version}": json.dumps({"sha": revision}).encode(),
            f"{api}/contents/LICENSE?ref={revision}": (
                licence if damage != "licence" else b"Changed terms"
            ),
            old_url: old.read_bytes(),
            url: new.read_bytes() if damage != "asset" else b"Unexpected ZIP bytes",
        }
        return io.BytesIO(responses[requested])

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    pins = tmp_path / "haplogrep_trees.json"
    original = {
        "trees": {tree: {"version": old_version, "url": old_url, **file_pin(old)}}
    }
    write_json(pins, original)
    out = tmp_path / "stage"
    args = parse_args(
        [
            tree, "--online", "--version", version, "--output", str(out),
            "--license-sha256", hashlib.sha256(licence).hexdigest(),
        ]
    )  # fmt: skip

    if damage is not None:
        with pytest.raises(ValueError, match="SHA-256"):
            stage(args, mt_pins=pins)
        assert not (out / "review.json").exists()
        assert not (out / "inputs/candidate.zip").exists()
        if damage != "asset":
            assert url not in calls
        return

    stage(args, mt_pins=pins)
    assert check.read_pins(pins) == original
    assert (out / f"{tree}-{version}.zip").read_bytes() == new.read_bytes()
    assert (out / "inputs/upstream-licence.txt").read_bytes() == licence
    review = check.read_pins(out / "review.json")
    assert review["changes"]["delta"] == 1
    assert review["changes"]["possible_renames"] == {
        "count": 1,
        "examples": [{"from": "C", "to": "D"}],
    }
    assert review["upstream"]["licence"]["url"] == (
        f"https://github.com/{repo}/blob/{revision}/LICENSE"
    )


def test_fetch_y_verifies_committed_bytes_not_worktree(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "ytree").mkdir(parents=True)
    tree = repo / "ytree/tree_1.1.zip"
    with zipfile.ZipFile(tree, "w") as archive:
        archive.writestr("tree_1.1.json", '{"id":"","children":[]}')
    licence = repo / "LICENSE.md"
    licence.write_bytes(b"Reviewed fixture terms\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "release"], check=True)
    revision = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    tree_sha, licence_sha = (file_pin(path)["sha256"] for path in (tree, licence))
    tree.write_bytes(b"Uncommitted bytes")
    out = tmp_path / "download"
    out.mkdir()
    monkeypatch.setattr(inputs, "YTREE_GIT_URL", repo.as_uri())
    checkout, _ = inputs.fetch_y(out, "1.1", revision, tree_sha, licence_sha)
    assert (out / "upstream-licence.txt").read_bytes() == licence.read_bytes()
    actual = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"])
    assert actual.decode().strip() == revision
    bad = tmp_path / "bad"
    bad.mkdir()
    with pytest.raises(ValueError, match=r"tree_1\.1\.zip: SHA-256"):
        inputs.fetch_y(bad, "1.1", revision, "0" * 64, licence_sha)


@pytest.fixture
def y_stage_inputs(tmp_path):
    args = argparse.Namespace(
        tree="yfull",
        online=False,
        version="1.1",
        release=1,
        output=tmp_path / "stage",
        previous=tmp_path / "tree.tar.gz",
        previous_positions=tmp_path / "positions.tar.gz",
        ybrowse_date="2026-12-01",
        max_marker_drop_percent=10,
        ytree=tmp_path,
        ybrowse=tmp_path,
        chains=tmp_path,
        ref_hg38=tmp_path,
        ref_hg19=tmp_path,
        ref_t2t=tmp_path,
        major_tables=tmp_path,
    )
    info = {
        "positions": {"snp_groups": {"snp_groups": 10}},
        "builds": {build: {"markers": 10} for build in ("hg38", "hg19", "t2t")},
    }
    write_pack(
        {
            "tree.json": json.dumps(
                {ROOT_KEY: ["R"], "R": ["R-old"], "R-old": []}
            ).encode()
        },
        args.previous,
    )
    write_pack(
        {
            "build_info.json": json.dumps(info).encode(),
            "hg38/new_positions.txt": b"chrY\tS1\tR-old\t11\tG->A\tG\tA\n",
        },
        args.previous_positions,
    )
    pin = {
        "version": "1.0",
        "qc": "yfull",
        "modules": {
            "tree": {
                **file_pin(args.previous),
                "url": "https://example.org/yleaf-yfull-v1.0-2/tree",
            },
            "positions": {
                **file_pin(args.previous_positions),
                "url": "https://example.org/yleaf-yfull-v1.0-2/positions",
            },
        },
    }
    return args, pin, info


def supply_y_build(monkeypatch, args, info, *, mismatch=False):
    def build(argv, *, cwd, check):
        out = Path(argv[argv.index("--output") + 1])
        out.mkdir(parents=True)
        tree = json.dumps({ROOT_KEY: ["R"], "R": ["R1"], "R1": []}).encode()
        if mismatch and out.name == "rebuild":
            tree += b"\n"
        write_pack({"tree.json": tree}, out / f"yfull-tree-{args.version}.tar.gz")
        write_pack(
            {"hg38/new_positions.txt": b"chrY\tS1-alias\tR1\t11\tG->A\tG\tA\n"},
            out / f"yfull-ybrowse-positions-{args.version}.tar.gz",
        )
        write_json(
            out / f"yfull-ybrowse-positions-{args.version}.build_info.json", info
        )
        write_json(
            out / "trees_entry.json",
            {
                "version": args.version,
                "modules": {
                    "tree": {
                        "source": "https://github.com/YFullTeam/YTree/blob/new/ytree/tree_1.1.zip"
                    },
                    "positions": {
                        "source": "YBrowse snps_hg38.csv retrieved 2026-12-01"
                    },
                },
            },
        )

    monkeypatch.setattr(subprocess, "run", build)


def test_stage_writes_candidate_pins_rights_and_count_deltas(
    tmp_path, monkeypatch, y_stage_inputs
):
    args, pin, info = y_stage_inputs
    pins = tmp_path / "trees.json"
    original = {"trees": {"yfull": pin, "theytree": {"version": "v0.0.26"}}}
    write_json(pins, original)
    from scripts.refresh_lineage_trees import RIGHTS

    info["builds"]["hg19"]["markers"] += 1
    supply_y_build(monkeypatch, args, info)
    stage(args, y_pins=pins)
    candidate = check.read_pins(args.output / "trees.json")
    assert candidate["trees"]["yfull"]["version"] == "1.1"
    assert candidate["trees"]["yfull"]["qc"] == "yfull"
    assert candidate["trees"]["theytree"] == original["trees"]["theytree"]
    assert check.read_pins(pins) == original
    report = check.read_pins(args.output / "review.json")
    assert report["marker_counts"]["hg19"] == {"before": 10, "after": 11, "delta": 1}
    assert report["changes"]["added"]["examples"] == ["R1"]
    assert report["changes"]["delta"] == 0
    assert report["changes"]["before"] == 2
    assert report["changes"]["possible_renames"]["examples"] == [
        {"from": "R-old", "to": "R1"}
    ]
    assert not (args.output / "rebuild").exists()
    rights = check.read_pins(args.output / RIGHTS.name)["records"]
    tree = next(row for row in rights if row["entries"] == ["yfull/tree"])
    assert (
        tree["license_url"] == "https://github.com/YFullTeam/YTree/blob/new/LICENSE.md"
    )
    assert (
        tree["source_url"].endswith("/tree_1.1.zip")
        and "YFull YTree 1.1;" in tree["attribution"]
    )
    polarity = next(row for row in rights if "ftdna/polarity" in row["entries"])
    assert "yfull/positions" not in polarity["entries"]
    assert polarity == next(
        {**row, "entries": ["ftdna/polarity", "isogg/polarity"]}
        for row in check.read_pins(RIGHTS)["records"]
        if "ftdna/polarity" in row["entries"]
    )


def test_stage_rejects_reuse_of_shipped_release_before_build(tmp_path, y_stage_inputs):
    args, pin, _ = y_stage_inputs
    args.version, args.release = "1.0", 2
    pins = tmp_path / "trees.json"
    write_json(pins, {"trees": {"yfull": pin}})
    with pytest.raises(ValueError, match="do not overwrite the shipped release"):
        stage(args, y_pins=pins)
    assert not args.output.exists()


def test_stage_y_rejects_non_reproducible_build(monkeypatch, y_stage_inputs):
    args, pin, info = y_stage_inputs
    supply_y_build(monkeypatch, args, info, mismatch=True)
    with pytest.raises(ValueError, match="different SHA-256 inventories"):
        stage_y(args, args.output, pin)
    assert not (args.output / "trees.json").exists()
