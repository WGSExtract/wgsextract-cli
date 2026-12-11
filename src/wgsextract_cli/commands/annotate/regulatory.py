import errno
import subprocess
from contextlib import suppress
from io import TextIOWrapper
from pathlib import Path

from wgsextract_cli.api.vcf_specs.annotations import AnnotateRegulatoryParams
from wgsextract_cli.commands.vcf.annotation_helpers import (
    annotation_context,
    record_annotated,
)
from wgsextract_cli.commands.vcf.basic import vcf_input_handler
from wgsextract_cli.core import regulatory_data, regulatory_overlap, stop
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.paths import same_path
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import (
    ToolExecutionError,
    UsageError,
    WGSExtractError,
    popen,
    run_command,
)

REGULATORY_ANNOTATED = "regulatory_annotated.vcf.gz"


def _annotate(
    input_file: str,
    staged: str,
    table: Path,
    source: dict[str, str],
    threads: int | None,
) -> None:
    compress = ["bgzip", "-c"]
    if threads is not None:
        compress += ["-@", str(threads)]
    with (
        open(staged, "wb") as sink,
        popen(
            ["bcftools", "view", "--no-version", input_file],
            stdout=subprocess.PIPE,
        ) as reader,
        popen(compress, stdin=subprocess.PIPE, stdout=sink) as writer,
    ):
        assert reader.stdout is not None and writer.stdin is not None
        try:
            with TextIOWrapper(
                reader.stdout, encoding="utf-8", errors="surrogateescape"
            ) as lines:
                for line in regulatory_overlap.annotate_lines(lines, table, source):
                    writer.stdin.write(line.encode("utf-8", errors="surrogateescape"))
            writer.stdin.close()
            reader_code = reader.wait()
            stop.propagate_child_stop(reader_code)
            writer_code = writer.wait()
            stop.propagate_child_stop(writer_code)
            if reader_code or writer_code:
                raise WGSExtractError(
                    "Could not read the VCF or compress its annotation output."
                )
        except BaseException as error:
            try:
                stop.propagate_child_stop(None)
                if isinstance(error, ValueError):
                    suspect = reader
                elif isinstance(error, BrokenPipeError) or (
                    isinstance(error, OSError) and error.errno == errno.EINVAL
                ):
                    # The Windows CRT can report a closed pipe as EINVAL.
                    suspect = writer
                else:
                    raise
                with suppress(subprocess.TimeoutExpired):
                    stop.propagate_child_stop(suspect.wait(timeout=1))
            finally:
                reader.kill()
                writer.kill()
                with suppress(OSError):
                    writer.stdin.close()
            raise
    try:
        run_command(["tabix", "-p", "vcf", staged])
    except ToolExecutionError as error:
        stop.propagate_child_stop(error.returncode)
        raise


def run_regulatory(params: AnnotateRegulatoryParams) -> None:
    verify_dependencies(["bcftools", "bgzip", "tabix"])
    input_file, outdir, lib = annotation_context(params, REGULATORY_ANNOTATED)
    regulatory_overlap.require_grch38(input_file)
    table = regulatory_data.path(lib.root)
    final = Path(outdir, REGULATORY_ANNOTATED)
    if same_path(input_file, final):
        raise UsageError(
            "annotate regulatory would overwrite its input; choose another --outdir."
        )
    with regulatory_data.snapshot(table, final.parent) as (track, source):
        with atomic_output(final) as staged:
            _annotate(input_file, staged, track, source, params.threads)
    result = current_result()
    result.set_details({"regulatory_source": source})
    result.add_input(table, "regulatory_track")
    result.add_input(regulatory_data.index(table), "regulatory_track_index")
    record_annotated(str(final))


cmd_regulatory = vcf_input_handler(AnnotateRegulatoryParams, run_regulatory)
