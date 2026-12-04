#!/usr/bin/env python3
"""Build a disposable, offline workspace for reviewing the Next desktop UI."""

import argparse
import gzip
import json
import shutil
import subprocess
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from wgsextract_cli.core.artifacts import ArtifactRecord
from wgsextract_cli.core.result_files import FileRecord
from wgsextract_cli.core.results import CommandResult, Provenance, Scalar
from wgsextract_cli.server.job_record import Job, save_record
from wgsextract_cli.server.library import _id
from wgsextract_cli.server.operations import find, params_from_json

SEQUENCE = "ACGT" * 25
CALLS = "# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t101\tAG\nrs2\t1\t129\tCT\n"
CREATED = "2026-05-04T10:00:00+00:00"
FINISHED = "2026-05-04T10:03:00+00:00"


def run(*args: str | Path, stdout: Path | None = None) -> None:
    if stdout is None:
        subprocess.run(args, check=True)
    else:
        with stdout.open("wb") as stream:
            subprocess.run(args, check=True, stdout=stream)


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def dump(path: Path, value: object) -> Path:
    return write(path, json.dumps(value, indent=2) + "\n")


def alignments(library: Path, references: Path) -> dict[str, Path]:
    fasta = references / "genomes" / "parity-hs38.fa.gz"
    plain = write(
        fasta.with_suffix(""),
        ">chr1\n" + ("ACGT" * 20 + "\n") * 150 + ">chrM\n" + ("ACGT" * 20 + "\n") * 25,
    )
    run("bgzip", "-c", plain, stdout=fasta)
    plain.unlink()
    run("samtools", "faidx", fasta)
    run("samtools", "dict", "-o", fasta.with_name("parity-hs38.dict"), fasta)
    paths = {}
    for key, person, filename, lengths, index in (
        ("son", "Reginald", "reginald-mcdonald.GRCh38.30x.cram", (12000, 2000), True),
        ("father", "Gordon", "60820188479016.bam", (249250621, 243199373), True),
        ("aligned", "Gordon", "60820188479016_aligned.cram", (12000, 2000), True),
        ("nebula", "Alex", "NG1A2B3C4D.bam", (248956422, 242193529), False),
    ):
        cram = filename.endswith(".cram")
        contigs = ("chr1", "chrM") if cram else ("chr1", "chr2")
        sam = write(
            library / person / "synthetic.sam",
            "@HD\tVN:1.6\tSO:coordinate\n"
            + "".join(
                f"@SQ\tSN:{name}\tLN:{size}\n"
                for name, size in zip(contigs, lengths, strict=True)
            )
            + f"@RG\tID:parity\tSM:{person}\n"
            + f"read1\t0\tchr1\t101\t60\t100M\t*\t0\t0\t{SEQUENCE}\t{'I' * 100}\tRG:Z:parity\n",
        )
        path = library / person / filename
        flags = ("-C", "-T", fasta) if cram else ("-b",)
        run("samtools", "view", "--no-PG", *flags, "-o", path, sam)
        sam.unlink()
        run("samtools", "quickcheck", path)
        if index:
            run("samtools", "index", path)
        paths[key] = path
    return paths


def other_inputs(library: Path) -> tuple[Path, Path]:
    vcf = write(
        library / "Helen" / "synthetic.vcf",
        "##fileformat=VCFv4.2\n##source=DeepVariant-synthetic-fixture\n"
        "##contig=<ID=chr1,length=12000,assembly=GRCh38>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHelen\n"
        "chr1\t101\trs1\tA\tG\t50\tPASS\t.\tGT\t0/1\n"
        "chr1\t129\trs2\tA\tC\t50\tPASS\t.\tGT\t1/1\n",
    )
    calls = vcf.with_name("helen-mcdonald.deepvariant.vcf.gz")
    run("bcftools", "view", "--no-version", "-Oz", "-o", calls, vcf)
    run("bcftools", "index", "-t", calls)
    vcf.unlink()
    kit = write(
        library / "Alex" / "genome_Alex_v5_Full_20241103.txt",
        "# Synthetic example in 23andMe format; human build 37 (GRCh37).\n" + CALLS,
    )
    for mate, bases in ((1, SEQUENCE), (2, SEQUENCE[::-1])):
        path = library / f"60820188474839_SA_L001_R{mate}_001.fastq.gz"
        path.write_bytes(
            gzip.compress(
                f"@read1/{mate}\n{bases}\n+\n{'I' * len(bases)}\n".encode(), mtime=0
            )
        )
    return calls, kit


def input_record(path: Path, sample: str | None) -> FileRecord:
    record = FileRecord.describe(path, "input")
    if sample:
        record.artifact = ArtifactRecord(origin="external", samples=[sample])
    return record


def saved_params(name: str, values: dict[str, object]) -> dict[str, object]:
    op = find(name)
    return op.request_values(params_from_json(op, values))


def saved_result(
    op: str, source: FileRecord, outputs: list[FileRecord], **metrics: Scalar
) -> dict[str, object]:
    return CommandResult(
        command=op.replace("/", " "),
        inputs=[source],
        outputs=outputs,
        metrics=metrics,
        provenance=Provenance(started=CREATED, finished=FINISHED, elapsed_s=180),
    ).to_dict()


def history(directory: Path, paths: dict[str, Path], calls: Path, alex: Path) -> None:
    run_dir = calls.parent / "wgse" / "microarray"
    run_dir.mkdir(parents=True)
    kit = run_dir / "genome_Helen_CombinedKit.zip"
    with ZipFile(kit, "w") as archive:
        archive.writestr(
            ZipInfo("helen-mcdonald_CombinedKit.txt"),
            "# Synthetic demo output; do not upload.\n" + CALLS,
            compress_type=ZIP_DEFLATED,
        )
    myheritage = run_dir / "helen-mcdonald_MyHeritage_V2.csv.gz"
    myheritage.write_bytes(
        gzip.compress(
            b"# Synthetic demo output; do not upload.\nrsid,chromosome,position,genotype\nrs1,1,101,AG\n",
            mtime=0,
        )
    )
    export = Job(
        "parity-export",
        "microarray",
        "job",
        saved_params(
            "microarray",
            {
                "input": str(calls),
                "formats": "all,myheritage_v2",
                "outdir": str(run_dir),
            },
        ),
        status="succeeded",
        created=CREATED,
        started=CREATED,
        finished=FINISHED,
        exit_code=0,
        result=saved_result(
            "microarray",
            input_record(calls, "Helen"),
            [
                FileRecord.describe(path, role, metrics={"format": fmt})
                for path, role, fmt in (
                    (kit, "combined_kit", "all"),
                    (myheritage, "vendor_kit", "myheritage_v2"),
                )
            ],
            vcf_multisample=False,
            autosomal_called=2,
        ),
    )
    failed = Job(
        "parity-failed",
        "bam/index",
        "job",
        saved_params("bam/index", {"input": str(paths["nebula"])}),
        status="failed",
        created=CREATED,
        started=CREATED,
        finished=FINISHED,
        exit_code=1,
        error={
            "kind": "failure",
            "message": "Synthetic example: index could not be written.",
        },
    )
    alignment = Job(
        "parity-realign",
        "realign",
        "job",
        saved_params(
            "realign",
            {
                "input": str(paths["father"]),
                "outdir": str(paths["aligned"].parent),
                "format": "CRAM",
            },
        ),
        status="interrupted",
        created=CREATED,
        started=CREATED,
        finished=FINISHED,
        progress={
            "fraction": 0.47,
            "fraction_scope": "job",
            "stage": "Align",
            "step": "Align",
            "step_status": "running",
            "message": "Aligning synthetic reads",
        },
        error={
            "kind": "cancelled",
            "message": "Synthetic checkpoint: the desktop closed before alignment finished.",
        },
    )
    results = (
        (
            "son-y",
            "lineage/y-haplogroup",
            paths["son"],
            "Reginald",
            {"haplogroup": "J-ZS241"},
        ),
        (
            "son-mt",
            "lineage/mt-haplogroup",
            paths["son"],
            "Reginald",
            {"haplogroup": "K1a1b1a"},
        ),
        (
            "son-ancestry",
            "qc/ancestry",
            paths["son"],
            "Reginald",
            {"ancestry_k7_europe": 0.9, "ancestry_k7_west_asia": 0.1},
        ),
        (
            "alex-ancestry",
            "qc/ancestry",
            alex,
            None,
            {"ancestry_k7_europe": 0.8, "ancestry_k7_americas": 0.2},
        ),
    )
    saved_results = []
    for label, op, source, sample, metrics in results:
        artifact = dump(
            source.parent / "wgse" / f"{label}.json", {"synthetic": True, **metrics}
        )
        saved_results.append(
            Job(
                f"parity-{label}",
                op,
                "job",
                saved_params(
                    op, {"input": str(source), "outdir": str(artifact.parent)}
                ),
                status="succeeded",
                created=CREATED,
                started=CREATED,
                finished=FINISHED,
                exit_code=0,
                result=saved_result(
                    op,
                    input_record(source, sample),
                    [FileRecord.describe(artifact, "output")],
                    synthetic_preview=True,
                    **metrics,
                ),
            )
        )
    directory.mkdir(parents=True)
    for job in (export, failed, alignment, *saved_results):
        save_record(directory, job.record())
        write(directory / f"{job.id}.log", "Synthetic parity review record.\n")


def build(root: Path, runtime_home: str) -> None:
    home = root / "home"
    workspace = home / runtime_home
    library = workspace / "mygenomes"
    references = workspace / "references"
    output = workspace / "outputs"
    state = workspace / "state"
    paths = alignments(library, references)
    calls, alex = other_inputs(library)
    write(workspace / ".users-workspace", "WGS Extract users workspace\n")
    (workspace / "scratch").mkdir()
    output.mkdir()
    write(
        workspace / "config.toml",
        "\n".join(
            f"{key} = {json.dumps(str(path))}"
            for key, path in {
                "dataset_library": library,
                "reference_library": references,
                "reference_genome_library": references / "genomes",
                "output_directory": output,
                "temp_directory": workspace / "scratch",
                "state_directory": state,
            }.items()
        )
        + f"\nserver_allowed_paths = [{json.dumps(str(library))}]\n",
    )
    dump(
        state / "server" / "library.json",
        {
            "revision": "next-parity-fixture",
            "assignments": {},
            "visibility": {},
            "people": {
                _id(library / name): {"relationship": relationship}
                for name, relationship in (
                    ("Reginald", "son"),
                    ("Gordon", "father"),
                    ("Helen", "mother"),
                )
            },
        },
    )
    history(state / "server" / "jobs", paths, calls, alex)


def missing_tools() -> list[str]:
    return [
        tool for tool in ("samtools", "bcftools", "bgzip") if not shutil.which(tool)
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="new directory under out/")
    parser.add_argument(
        "--installed",
        action="store_true",
        help="use installed-app workspace name (wgs-extract)",
    )
    args = parser.parse_args()
    missing = missing_tools()
    if missing:
        parser.error(f"tools not found on PATH: {', '.join(missing)}")
    root = args.destination.resolve()
    try:
        root.mkdir(parents=True)
    except FileExistsError:
        parser.error(f"destination exists: {root}; choose a new directory")
    build(root, "wgs-extract" if args.installed else "wgs-extract-dev")
    print(root / "home")


if __name__ == "__main__":
    main()
