"""Public library state transitions for coupled read defaults."""

import json
from argparse import Namespace
from pathlib import Path

import pytest

from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genome_library import apply_genome_selection
from wgsextract_cli.core.mygenomes.catalog import CatalogFile, Entry, entry
from wgsextract_cli.core.mygenomes.library import resolve_entry_inputs, summary
from wgsextract_cli.core.mygenomes.plan import (
    add_files,
    remove_files,
    set_entry_metadata,
)
from wgsextract_cli.core.utils import WGSExtractError


@pytest.fixture
def sample(tmp_path):
    root = tmp_path / "genomes"
    folder = root / "sample"
    folder.mkdir(parents=True)
    settings["genome_library"] = str(root)
    return Entry("sample", folder, "Sample")


def reads(sample, name):
    path = sample.folder / name
    path.write_text("@read\nACGT\n+\nIIII\n")
    return CatalogFile(path, "fastq", "lab", size=path.stat().st_size)


def reload(sample):
    sample.save()
    return entry(sample.id, sample.folder.parent)


def select_reads():
    args = Namespace(
        genome="sample",
        command="reads",
        reads_cmd="align",
        r1=None,
        r2=None,
        outdir=None,
    )
    apply_genome_selection(args, set())
    return args


def test_r2_arrival_unlabelled_ambiguity_does_not_save_a_choice(sample):
    r2 = reads(sample, "sample_R2.fq")
    add_files(sample, [r2])
    sample = reload(sample)
    assert not sample.primary
    single = reads(sample, "other.fq")
    add_files(sample, [single])
    sample = reload(sample)
    assert not sample.primary
    with pytest.raises(WGSExtractError):
        select_reads()
    remove_files(sample, [single.path])
    r1 = reads(sample, "sample_R1.fq")
    add_files(sample, [r1])
    sample = reload(sample)
    assert sample.primary == {"fastq_r1": r1.path, "fastq_r2": r2.path}
    selected = select_reads()
    assert (Path(selected.r1), Path(selected.r2)) == (r1.path, r2.path)


def test_removed_r1_keeps_its_r2_and_does_not_mix_lanes(sample):
    a1, a2 = reads(sample, "sample_L001_R1.fq"), reads(sample, "sample_L001_R2.fq")
    add_files(sample, [a1, a2])
    b1, b2 = reads(sample, "sample_L002_R1.fq"), reads(sample, "sample_L002_R2.fq")
    add_files(sample, [b1, b2])
    remove_files(sample, [a1.path])
    sample = reload(sample)
    assert a1.path.exists()
    assert sample.primary == {"fastq_r2": a2.path}
    with pytest.raises(WGSExtractError):
        select_reads()
    assert entry(sample.id, sample.folder.parent).primary == sample.primary


def test_unavailable_pair_survives_unrelated_commands_and_reload(sample):
    r1, r2 = reads(sample, "sample_R1.fq"), reads(sample, "sample_R2.fq")
    add_files(sample, [r1, r2])
    sample = reload(sample)
    original = sample.primary
    r2.path.rename(r2.path.with_suffix(".offline"))
    add_files(sample, [reads(sample, "unlabelled.fq")])
    sample = reload(sample)
    assert sample.primary == original
    summary(sample)
    resolve_entry_inputs(sample.id)
    set_entry_metadata(sample, name="Changed")
    sample = reload(sample)
    assert sample.primary == original
    with pytest.raises(WGSExtractError):
        select_reads()
    r2.path.with_suffix(".offline").rename(r2.path)
    selected = select_reads()
    assert (Path(selected.r1), Path(selected.r2)) == (r1.path, r2.path)


@pytest.mark.parametrize("command", ["info", "vcf"])
def test_unrelated_selection_does_not_write_read_slots(sample, command):
    reads(sample, "sample_R1.fq")
    reads(sample, "sample_R2.fq")
    alignment = sample.folder / "sample.bam"
    alignment.touch()
    vcf = sample.folder / "sample.vcf.gz"
    vcf.touch()
    sample.set_primary("alignment", alignment)
    sample.set_primary("vcf", vcf)
    sample = reload(sample)
    before = sample.config_path.read_bytes()
    args = Namespace(
        genome=sample.id,
        command=command,
        vcf_cmd="filter",
        input=None,
        vcf_input=None,
        outdir=None,
    )
    apply_genome_selection(args, set())
    assert sample.config_path.read_bytes() == before
    assert "fastq_r1" not in entry(sample.id, sample.folder.parent).primary


def test_bad_pair_does_not_break_summary_or_metadata_save(sample):
    r1 = reads(sample, "sample_R1.fq")
    sample.files = [r1]
    sample.set_primary("fastq_r1", r1.path)
    sample.set_primary("fastq_r2", r1.path)
    sample = reload(sample)
    assert summary(sample)["name"] == "Sample"
    assert resolve_entry_inputs(sample.id) == (None, [])
    set_entry_metadata(sample, name="Still editable")
    sample = reload(sample)
    assert summary(sample)["name"] == "Still editable"
    with pytest.raises(WGSExtractError):
        select_reads()


def test_explicit_unlabelled_pair_flags_are_atomic(sample):
    from wgsextract_cli import api

    first, second = reads(sample, "one.fq"), reads(sample, "two.fq")
    add_files(sample, [first, second])
    sample = reload(sample)
    result = api.library.set_entry(
        api.LibrarySetParams(
            entry=sample.id,
            mygenomes_library=sample.folder.parent,
            r1=first.path,
            r2=second.path,
        )
    )
    assert result.exit_code == 0
    saved = entry(sample.id, sample.folder.parent)
    assert saved.primary == {"fastq_r1": first.path, "fastq_r2": second.path}
    before = saved.config_path.read_bytes()
    rejected = api.library.set_entry(
        api.LibrarySetParams(
            entry=sample.id,
            mygenomes_library=sample.folder.parent,
            r1=first.path,
            r2=first.path,
        ),
        check=False,
    )
    assert rejected.exit_code != 0
    assert saved.config_path.read_bytes() == before


@pytest.mark.parametrize("slot", ["r1", "r2"])
def test_pair_flags_require_both(sample, slot):
    from wgsextract_cli import api

    path = reads(sample, "one.fq").path
    with pytest.raises(WGSExtractError, match="together"):
        api.LibrarySetParams(entry=sample.id, **{slot: path})


def test_primary_pair_and_nonread_defaults_can_coexist(sample):
    from wgsextract_cli import api

    first, second = reads(sample, "s_R1.fq"), reads(sample, "s_R2.fq")
    alignment = sample.folder / "s.bam"
    alignment.touch()
    add_files(sample, [first, second, CatalogFile(alignment, "alignment", "lab")])
    sample = reload(sample)
    result = api.library.set_entry(
        api.LibrarySetParams(
            entry=sample.id,
            mygenomes_library=sample.folder.parent,
            r1=first.path,
            r2=second.path,
            primary=(alignment,),
        )
    )
    assert result.exit_code == 0
    assert entry(sample.id, sample.folder.parent).primary == {
        "alignment": alignment,
        "fastq_r1": first.path,
        "fastq_r2": second.path,
    }
    before = sample.config_path.read_bytes()
    rejected = api.library.set_entry(
        api.LibrarySetParams(
            entry=sample.id,
            mygenomes_library=sample.folder.parent,
            r1=first.path,
            r2=second.path,
            primary=(first.path,),
        ),
        check=False,
    )
    assert rejected.error is not None and "not both" in rejected.error.message
    assert sample.config_path.read_bytes() == before


def test_labelled_primary_pair_can_cross_folders(sample):
    from wgsextract_cli import api

    first = reads(sample, "s_R1.fq")
    outside = sample.folder.parent / "outside"
    outside.mkdir()
    second = outside / "s_R2.fq"
    second.write_bytes(first.path.read_bytes())
    add_files(sample, [first, CatalogFile(second, "fastq", "lab")])
    sample = reload(sample)
    result = api.library.set_entry(
        api.LibrarySetParams(
            entry=sample.id,
            mygenomes_library=sample.folder.parent,
            primary=(second, first.path),
        )
    )
    assert result.exit_code == 0
    assert entry(sample.id, sample.folder.parent).primary == {
        "fastq_r1": first.path,
        "fastq_r2": second,
    }


def test_ambiguous_primary_edit_names_explicit_pair_flags(sample):
    from wgsextract_cli import api

    first, second = reads(sample, "one.fq"), reads(sample, "two.fq")
    add_files(sample, [first, second])
    sample = reload(sample)
    before = sample.config_path.read_bytes()
    result = api.library.set_entry(
        api.LibrarySetParams(
            entry=sample.id,
            mygenomes_library=sample.folder.parent,
            primary=(first.path, second.path),
        ),
        check=False,
    )
    assert result.error is not None and "--r1 PATH --r2 PATH" in result.error.message
    assert sample.config_path.read_bytes() == before


def test_removed_r2_preserves_r1_only_after_reload(sample):
    first, second = reads(sample, "s_R1.fq"), reads(sample, "s_R2.fq")
    add_files(sample, [first, second])
    remove_files(sample, [second.path])
    sample = reload(sample)
    assert sample.primary == {"fastq_r1": first.path}
    selected = select_reads()
    assert selected.r1 == str(first.path) and selected.r2 is None


@pytest.mark.parametrize(
    "case",
    json.loads((Path(__file__).parent / "fixtures/read_set/names.json").read_text()),
    ids=lambda case: case["path"],
)
def test_shared_read_filename_observations(case):
    from wgsextract_cli.core.read_names import read_name

    assert read_name(Path(case["path"])) == (
        case["role"],
        case["family"],
        case["extension"],
    )


@pytest.mark.parametrize(
    "case",
    json.loads(
        (Path(__file__).parent / "fixtures/read_set/name_sets.json").read_text()
    ),
    ids=lambda case: case["name"],
)
def test_shared_read_filename_sets(case, tmp_path):
    from wgsextract_cli.core.read_inventory import observe_read
    from wgsextract_cli.core.read_set import (
        ReadChoice,
        ReadSetRequest,
        resolve_read_set,
    )

    files = []
    for name in case["files"]:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"reads")
        files.append(observe_read(path))
    for inventory in (tuple(files), tuple(reversed(files))):
        result = resolve_read_set(ReadSetRequest(inventory))
        assert result.status == case["status"]
        if case["status"] == "complete_pair":
            assert result.selected.r1 == files[0]
            assert result.selected.r2 == files[1]
        else:
            assert result.selected is None
        choices = result.candidates or (result.selected,)
        assert (
            sorted(
                [files.index(c.r1), files.index(c.r2)] for c in choices if c.r1 and c.r2
            )
            == case["pairs"]
        )
        anchored = resolve_read_set(
            ReadSetRequest(inventory, saved=ReadChoice(files[0]))
        )
        assert anchored.selected.r1 == files[0]
        if "anchor" in case:
            assert anchored.selected.r2 == files[case["anchor"]]
        else:
            assert anchored.status == "single_end"
            assert anchored.selected.r2 is None


@pytest.mark.parametrize(
    "case",
    json.loads((Path(__file__).parent / "fixtures/read_set/ranking.json").read_text()),
    ids=lambda case: case["name"],
)
def test_catalogue_ranking_policy(case, tmp_path):
    from wgsextract_cli.core.read_inventory import (
        observe_read,
        ranked_read_default,
    )
    from wgsextract_cli.core.read_set import ReadSetRequest, resolve_read_set

    files = []
    for name in case["ranked_paths"]:
        path = tmp_path / name
        path.write_bytes(b"x" * case.get("sizes", {}).get(name, 1))
        files.append(observe_read(path))
    result = ranked_read_default(resolve_read_set(ReadSetRequest(tuple(files))))
    assert result.status == case["status"]
    assert result.selected is not None
    assert [
        Path(result.selected.r1.path).name,
        Path(result.selected.r2.path).name,
    ] == case["selected"]


def test_legacy_slots_without_catalog_records_are_not_replaced(sample):
    first = sample.folder / "missing_R1.fq"
    second = reads(sample, "missing_R2.fq")
    reads(sample, "unlabelled.fq")
    sample.set_primary("fastq_r1", first)
    sample.set_primary("fastq_r2", second.path)
    sample = reload(sample)
    before = sample.config_path.read_bytes()
    with pytest.raises(WGSExtractError):
        select_reads()
    assert sample.config_path.read_bytes() == before
    assert sample.primary == {"fastq_r1": first, "fastq_r2": second.path}


def test_r2_only_unmounted_choice_never_fills_r1(sample):
    outside = sample.folder.parent / "drive"
    outside.mkdir()
    second = outside / "s_R2.fq"
    second.write_text("@r\nACGT\n+\nIIII\n")
    sample.set_primary("fastq_r2", second)
    reads(sample, "unlabelled.fq")
    sample = reload(sample)
    outside.rename(outside.with_name("unmounted"))
    before = sample.config_path.read_bytes()
    with pytest.raises(WGSExtractError):
        select_reads()
    assert sample.config_path.read_bytes() == before
    outside.with_name("unmounted").rename(outside)
    with pytest.raises(WGSExtractError):
        select_reads()
    assert sample.config_path.read_bytes() == before


def test_direct_primary_edit_validates_the_whole_read_choice(sample):
    from wgsextract_cli.core.mygenomes.plan import set_primary

    second = reads(sample, "s_R2.fq")
    add_files(sample, [second])
    with pytest.raises(WGSExtractError, match="--r1 PATH --r2 PATH"):
        set_primary(sample, second.path)
    assert sample.primary == {}


def test_cli_pair_flags_and_labelled_primary_edits(sample, capsys):
    import json

    from wgsextract_cli.main import main

    first, second = reads(sample, "s_R1.fq"), reads(sample, "s_R2.fq")
    add_files(sample, [first, second])
    sample = reload(sample)
    config = sample.folder.parent / "config.toml"
    config.write_text(f"mygenomes_library = {json.dumps(str(sample.folder.parent))}\n")
    main(
        [
            "--config",
            str(config),
            "--json",
            "library",
            "set",
            sample.id,
            "--r1",
            str(first.path),
            "--r2",
            str(second.path),
        ]
    )
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert entry(sample.id, sample.folder.parent).primary == {
        "fastq_r1": first.path,
        "fastq_r2": second.path,
    }


def test_invalid_pair_is_local_to_read_consumers_in_public_library_api(sample):
    from wgsextract_cli import api

    first = reads(sample, "s_R1.fq")
    alias = sample.folder / "s_R2.fq"
    alias.hardlink_to(first.path)
    sample.files = [first, CatalogFile(alias, "fastq", "lab")]
    sample.set_primary("fastq_r1", first.path)
    sample.set_primary("fastq_r2", alias)
    sample = reload(sample)
    healthy_folder = sample.folder.parent / "healthy"
    healthy_folder.mkdir()
    healthy = Entry("healthy", healthy_folder, "Healthy")
    add_files(healthy, [reads(healthy, "h_R1.fq")])
    healthy.save()
    library = sample.folder.parent
    listed = api.library.list_entries(api.LibraryListParams(mygenomes_library=library))
    assert {item["id"] for item in listed.details["entries"]} == {sample.id, healthy.id}
    shown = api.library.show(
        api.LibraryShowParams(entry=sample.id, mygenomes_library=library)
    )
    assert shown.exit_code == 0
    changed = api.library.set_entry(
        api.LibrarySetParams(entry=sample.id, mygenomes_library=library, name="Changed")
    )
    assert changed.exit_code == 0
    assert entry(sample.id, library).primary == {
        "fastq_r1": first.path,
        "fastq_r2": alias,
    }


def test_r2_removal_stores_single_then_later_selection_can_infer(sample):
    import gzip

    first, second = reads(sample, "s_R1.fq"), reads(sample, "s_R2.fq")
    add_files(sample, [first, second])
    replacement = sample.folder / "s_R2.fq.gz"
    replacement.write_bytes(gzip.compress(second.path.read_bytes()))
    add_files(sample, [CatalogFile(replacement, "fastq", "lab")])
    remove_files(sample, [second.path])
    sample = reload(sample)
    assert sample.primary == {"fastq_r1": first.path}
    selected = select_reads()
    assert (Path(selected.r1), Path(selected.r2)) == (first.path, replacement)
    assert entry(sample.id, sample.folder.parent).primary == {
        "fastq_r1": first.path,
        "fastq_r2": replacement,
    }


@pytest.mark.parametrize("command", ["align", "fastp"])
@pytest.mark.parametrize("paired", [False, True])
def test_external_saved_read_selection(sample, tmp_path, command, paired):
    outside = tmp_path / "lab"
    outside.mkdir()
    first, second = outside / "sample_R1.fq", outside / "sample_R2.fq"
    first.write_text("@r\nACGT\n+\nIIII\n")
    if paired:
        second.write_bytes(first.read_bytes())
    sample.set_primary("fastq_r1", first)
    if paired:
        sample.set_primary("fastq_r2", second)
    sample = reload(sample)
    before = sample.config_path.read_bytes()
    args = Namespace(
        genome=sample.id,
        command="reads" if command == "align" else "qc",
        reads_cmd="align",
        qc_cmd="fastp" if command == "fastp" else None,
        r1=None,
        r2=None,
        outdir=None,
    )
    apply_genome_selection(args, set())
    assert args.r1 == str(first)
    assert args.r2 == (str(second) if paired else None)
    assert sample.config_path.read_bytes() == before


def test_external_ambiguous_read_selection_reports_paths(sample, tmp_path):
    outside = tmp_path / "lab"
    outside.mkdir()
    for lane in ("L001", "L002"):
        for mate in (1, 2):
            p = outside / f"s_{lane}_R{mate}.fq"
            p.write_text("@r\nA\n+\nI\n")
            sample.files.append(CatalogFile(p, "fastq", "lab"))
    sample = reload(sample)
    with pytest.raises(WGSExtractError, match="Ambiguous FASTQ") as error:
        select_reads()
    # Catalogue paths in diagnostics use POSIX separators on every platform.
    assert outside.as_posix() in str(error.value)


@pytest.mark.parametrize("stale", ["blank", "excluded"])
def test_discovery_persists_both_read_slots_as_one_choice(sample, stale):
    first, second = reads(sample, "s_R1.fq"), reads(sample, "s_R2.fq")
    if stale == "blank":
        sample.raw["fastq_r1"] = ""
    else:
        old = reads(sample, "old_R1.fq")
        sample.set_primary("fastq_r1", old.path)
        sample.excluded = [old.path.name]
    sample = reload(sample)
    select_reads()
    assert entry(sample.id, sample.folder.parent).primary == {
        "fastq_r1": first.path,
        "fastq_r2": second.path,
    }


def test_summary_explains_default_and_all_origin_tiers_without_saving(sample):
    a1, a2 = reads(sample, "a_R1.fq"), reads(sample, "a_R2.fq")
    b1, b2 = reads(sample, "b_R1.fq"), reads(sample, "b_R2.fq")
    b1.origin = b2.origin = "generated"
    sample.files = [a1, a2, b1, b2]
    sample.set_primary("fastq_r1", a1.path)
    sample.set_primary("fastq_r2", a2.path)
    sample = reload(sample)
    before = sample.config_path.read_bytes()
    row = summary(sample)
    assert row["read_diagnostics"]["alternative_sets"] == 1
    assert row["read_diagnostics"]["selected"] == [str(a1.path), str(a2.path)]
    assert "Default read set" in row["read_messages"][0]
    assert "--r1 PATH --r2 PATH" in row["read_messages"][0]
    assert sample.config_path.read_bytes() == before


@pytest.mark.parametrize("command", ["align", "fastp"])
def test_read_consumers_report_selection_without_changing_it(
    sample, monkeypatch, command
):
    a1, a2, b1, b2 = [
        reads(sample, name) for name in ("a_R1.fq", "a_R2.fq", "b_R1.fq", "b_R2.fq")
    ]
    sample.files = [a1, a2, b1, b2]
    sample.set_primary("fastq_r1", b1.path)
    sample.set_primary("fastq_r2", b2.path)
    sample = reload(sample)
    from wgsextract_cli.core.results import CommandResult, collecting

    result = CommandResult("reads align" if command == "align" else "qc fastp")
    args = Namespace(
        genome="sample",
        command="reads" if command == "align" else "qc",
        reads_cmd="align",
        qc_cmd="fastp" if command == "fastp" else None,
        r1=None,
        r2=None,
        outdir=None,
    )
    with collecting(result):
        apply_genome_selection(args, set())
    assert (args.r1, args.r2) == (str(b1.path), str(b2.path))
    assert len(result.warnings) == 1
    assert result.warnings[0].code == "read_selection"
    assert result.warnings[0].details["alternative_sets"] == 1
    assert str(b1.path) in result.warnings[0].message
    assert result.warnings[0].details["read_r1"] == str(b1.path)
    assert result.warnings[0].details["read_r2"] == str(b2.path)
    assert result.warnings[0].details["read_choice"] == "default"


@pytest.mark.parametrize("command", ["align", "fastp"])
def test_read_consumers_label_unsaved_lab_choice_automatic(sample, command):
    from wgsextract_cli.core.results import CommandResult, collecting

    lab = reads(sample, "lab.fq")
    generated = reads(sample, "generated.fq")
    generated.origin = "generated"
    sample.files = [lab, generated]
    sample = reload(sample)
    assert not sample.primary
    args = Namespace(
        genome=sample.id,
        command="reads" if command == "align" else "qc",
        reads_cmd="align" if command == "align" else None,
        qc_cmd="fastp" if command == "fastp" else None,
        r1=None,
        r2=None,
        outdir=None,
    )
    result = CommandResult("reads align" if command == "align" else "qc fastp")
    with collecting(result):
        apply_genome_selection(args, set())
    assert (args.r1, args.r2) == (str(lab.path), None)
    (warning,) = result.warnings
    assert warning.code == "read_selection"
    assert warning.details["read_choice"] == "automatic"
    assert warning.details["alternative_sets"] == 1
    assert warning.message.startswith("Automatically picked read set:")
    assert entry(sample.id, sample.folder.parent).primary == {"fastq_r1": lab.path}


def test_summary_keeps_bad_read_problem_local_and_single_choice_quiet(sample):
    file = reads(sample, "a_R1.fq")
    sample.files = [file]
    sample.set_primary("fastq_r1", file.path)
    assert summary(sample)["read_messages"] == []
    sample.set_primary("fastq_r2", file.path)
    row = summary(sample)
    assert row["read_diagnostics"]["status"] == "invalid"
    assert row["read_messages"]


def test_summary_labels_in_memory_auto_pick_without_persisting(sample):
    sample.files = [
        reads(sample, name) for name in ("a_R1.fq", "a_R2.fq", "b_R1.fq", "b_R2.fq")
    ]
    row = summary(sample)
    assert row["read_diagnostics"]["alternative_sets"] == 1
    assert row["read_diagnostics"]["choice"] == "automatic"
    assert "Automatically picked" in row["read_messages"][0]
    assert not sample.primary


@pytest.mark.parametrize("flags", [{"r1"}, {"r2"}, {"r1", "r2"}])
@pytest.mark.parametrize("command", ["align", "fastp"])
def test_explicit_run_reads_do_not_report_saved_selection(sample, flags, command):
    from wgsextract_cli.core.results import CommandResult, collecting

    a1, a2, b1, b2 = [
        reads(sample, name) for name in ("a_R1.fq", "a_R2.fq", "b_R1.fq", "b_R2.fq")
    ]
    sample.files = [a1, a2, b1, b2]
    sample.set_primary("fastq_r1", b1.path)
    sample.set_primary("fastq_r2", b2.path)
    sample = reload(sample)
    before = sample.config_path.read_bytes()
    args = Namespace(
        genome="sample",
        command="reads" if command == "align" else "qc",
        reads_cmd="align",
        qc_cmd="fastp" if command == "fastp" else None,
        r1=str(a1.path) if "r1" in flags else None,
        r2=str(a2.path) if "r2" in flags else None,
        outdir=None,
    )
    result = CommandResult("reads align" if command == "align" else "qc fastp")
    with collecting(result):
        apply_genome_selection(args, flags)
    assert (args.r1, args.r2) == (str(a1.path), str(a2.path))
    assert not result.warnings
    assert sample.config_path.read_bytes() == before


def test_summary_ambiguous_pacbio_points_to_read_config(sample):
    for name in ("one.ccs.bam", "two.subreads.bam"):
        path = sample.folder / name
        path.write_bytes(b"read BAM")
        sample.files.append(CatalogFile(path, "alignment", "lab"))
    row = summary(reload(sample))
    assert row["read_diagnostics"]["status"] == "ambiguous"
    assert row["read_diagnostics"]["selected"] == []
    (note,) = row["read_messages"]
    assert "fastq_r1" in note
    assert "genome-config.toml" in note
    assert "--r1" not in note
    assert "--primary" not in note


def test_pacbio_ambiguity_names_only_read_1_config_key(sample):
    for name in ("one.ccs.bam", "two.subreads.bam"):
        path = sample.folder / name
        path.write_bytes(b"read BAM")
        sample.files.append(CatalogFile(path, "alignment", "lab"))
    sample = reload(sample)
    with pytest.raises(WGSExtractError, match="Ambiguous PacBio read BAM") as error:
        select_reads()
    message = str(error.value)
    assert "fastq_r1" in message
    assert "genome-config.toml" in message
    assert "fastq_r2" not in message
    assert "library set" not in message
