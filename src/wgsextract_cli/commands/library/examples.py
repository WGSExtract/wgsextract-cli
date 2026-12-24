import argparse
import logging
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import tomli_w

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._params import Params
from wgsextract_cli.api._runtime import cancel_event, checkpoint
from wgsextract_cli.api._specs._examples_catalog import (
    ASPERA_MAX_BANDWIDTH,
    ASPERA_PORT,
    ASPERA_RESUME_PARTIAL,
    ASPERA_ROOT,
    COLLECTION_DIR,
    CONFIG_ROLES,
    EXAMPLES,
    HTTPS_ROOT,
    GenomeExample,
    _filter_examples_by_tags,
    _resolve_aspera_key,
    _select_examples,
    _target_root,
)
from wgsextract_cli.api._specs.library import (
    LibraryExamplesGetParams,
    LibraryExamplesListParams,
    LibraryExamplesRemoveParams,
    _download_paths,
    _filename,
    _partial_path,
)
from wgsextract_cli.core.atomic_output import publication_lock
from wgsextract_cli.core.config import configured_mygenomes_library
from wgsextract_cli.core.download_progress import (
    redact_url,
    redact_urls,
    report_transfer,
)
from wgsextract_cli.core.genome_library import (
    GENOME_CONFIG_NAME,
    genome_config_stamp,
    read_genome_config,
    write_genome_config,
)
from wgsextract_cli.core.ref_library.download_manifest import (
    manifest_path,
    verify_if_recorded,
)
from wgsextract_cli.core.ref_library.download_resume import bind_single_partial
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
    run_command,
)


def _resolve_method(method: str, aspera_key: str | None = None) -> str:
    if method in {"auto", "https"}:
        return "https"
    if method == "aspera":
        if shutil.which("ascp") is None:
            raise MissingDependencyError(
                "Aspera requested but 'ascp' is not installed. Use --method https."
            )
        if not _resolve_aspera_key(aspera_key):
            raise UsageError(
                "Aspera requested but no private key was found. Pass --aspera-key "
                "or use --method https."
            )
        return "aspera"
    raise WGSExtractError(f"Unsupported transfer method: {method}")


def _source_for(url_path: str, method: str) -> str:
    if url_path.startswith(("https://", "http://", "ftp://")):
        return url_path
    if method == "aspera":
        return f"{ASPERA_ROOT}/{url_path}"
    return f"{HTTPS_ROOT}/{url_path}"


def _planned_downloads(
    example: GenomeExample, example_dir: Path, method: str
) -> list[tuple[str, Path, str, str]]:
    return [
        (
            _source_for(file.url_path, file.transfer_method or method),
            example_dir / _filename(file.url_path),
            file.role,
            file.transfer_method or method,
        )
        for file in example.files
    ]


def catalog_download_plan(
    params: LibraryExamplesGetParams,
) -> list[tuple[str, Path]]:
    """Local-only plan; no Aspera authentication or connection checks."""
    collection = _target_root(params.mygenomes_library) / COLLECTION_DIR
    files = []
    for example in _select_examples(params.example_ids, params.all, params.tag):
        for source, destination, _, method in _planned_downloads(
            example,
            collection / example.example_id,
            "https" if params.method == "auto" else params.method,
        ):
            if method == "aspera":
                if not source.startswith(f"{ASPERA_ROOT}/"):
                    raise UsageError(
                        "This example requires HTTPS. Choose HTTPS or Auto."
                    )
                host, path = source.split(":", 1)
                source = f"fasp://{host.split('@', 1)[1]}{path}"
            files.append((source, destination))
    return files


def _aspera_transfer(source: str, partial: Path, key: Path, destination: Path) -> None:
    with publication_lock(partial, checkpoint=checkpoint):
        state = Path(f"{partial}.segments")
        if state.exists():
            partial.unlink(missing_ok=True)
            state.unlink()
        bind_single_partial(source, partial)
        run_command(
            [
                "ascp", "-i", str(key), "-k", ASPERA_RESUME_PARTIAL,
                # The public EBI endpoint needs encryption disabled.
                "-T", "-P", ASPERA_PORT, "-l", ASPERA_MAX_BANDWIDTH,
                source, str(partial),
            ],
            redact_output_urls=True,
        )  # fmt: skip
        # A partial's on-disk length does not prove which bytes arrived.
        report_transfer(destination.name, partial.stat().st_size, 0, 0)
        partial.replace(destination)
        Path(f"{partial}.source").unlink(missing_ok=True)
        manifest_path(destination).unlink(missing_ok=True)


def _download_file(
    source: str,
    destination: Path,
    method: str,
    aspera_key: str | None = None,
    *,
    force: bool = False,
) -> None:
    """Download into <destination>.partial (resuming it if present), then rename."""
    from wgsextract_cli.core.network_policy import require_network

    shared_http = method != "aspera" and urlparse(source).scheme in {"http", "https"}
    if not shared_http and method != "aspera":
        raise WGSExtractError("Example downloads require an HTTP or HTTPS URL.")
    if force or not shared_http:
        require_network(destination.name)
    if force:
        for path in _download_paths(destination):
            path.unlink(missing_ok=True)
    partial = _partial_path(destination)
    display_source = redact_url(source) if "://" in source else redact_urls(source)
    logging.info("Downloading %s", display_source)
    if shared_http:
        if not download_file(
            source, str(destination), cancel_event=cancel_event(), use_cache=not force
        ):
            checkpoint()  # a cancelled download is not a failed one
            raise WGSExtractError(f"Download failed. Re-run to resume from {partial}.")
        return
    try:
        key = _resolve_aspera_key(aspera_key)
        if key is None:
            raise WGSExtractError("No Aspera private key available.")
        _aspera_transfer(source, partial, key, destination)
    except (OSError, subprocess.SubprocessError, WGSExtractError) as e:
        raise WGSExtractError(
            f"Download failed for {display_source}: "
            f"{redact_urls(str(e), sources=(source,))}. "
            f"Re-run to resume from {partial}."
        ) from e


def _write_genome_config(example: GenomeExample, example_dir: Path) -> None:
    """Record the example's primary inputs (only the roles in CONFIG_ROLES)
    in its genome-config.toml, keeping every key already there: a re-run
    never drops the entry and files My Genomes recorded, nor an input someone
    chose. Saved under the catalog lock, and refused if the catalog changes
    while this runs."""
    config_path = example_dir / GENOME_CONFIG_NAME
    # Taken before reading, so a save in between is refused, not overwritten.
    stamp = genome_config_stamp(config_path)
    existing = read_genome_config(config_path)
    inputs = {
        file.role: _filename(file.url_path)
        for file in example.files
        if file.role in CONFIG_ROLES
    }
    write_genome_config(
        config_path,
        {**inputs, **existing},
        expected_stamp=stamp,
        check_stamp=True,
    )


def _print_plan(
    example: GenomeExample, planned: list[tuple[str, Path, str, str]]
) -> dict[str, object]:
    human_output(f"{example.example_id}: {example.label}")
    files = []
    for source, destination, role, _transfer_method in planned:
        display_source = redact_url(source) if "://" in source else redact_urls(source)
        human_output(f"  {role}: {display_source}")
        human_output(f"        -> {destination}")
        files.append({"role": role, "source": display_source, "path": str(destination)})
    return {"id": example.example_id, "label": example.label, "files": files}


def run_list(params: LibraryExamplesListParams) -> None:
    """List available example genomes, or report the test genome."""
    if params.test_genome:
        from wgsextract_cli.commands.library.mini_genome import report_test_genome

        report_test_genome(params)
        return
    collection = _target_root(params.mygenomes_library) / COLLECTION_DIR
    listed = []
    human_output(f"Target collection: {collection}")
    human_output()
    for example in _filter_examples_by_tags(EXAMPLES, params.tag):
        use = f"wgsextract --genome {COLLECTION_DIR}/{example.example_id} ..."
        human_output(f"{example.example_id}")
        human_output(f"  label: {example.label}")
        human_output(f"  type:  {example.data_type}")
        human_output(f"  size:  {example.size}")
        if example.tags:
            human_output(f"  tags:  {', '.join(example.tags)}")
        human_output(f"  files: {len(example.files)}")
        human_output(f"  use:   {use}")
        human_output()
        listed.append(
            {
                "id": example.example_id,
                "label": example.label,
                "type": example.data_type,
                "size": example.size,
                "tags": list(example.tags),
                "files": len(example.files),
                "use": use,
            }
        )
    current_result().set_details({"collection": str(collection), "examples": listed})


def run_download(params: LibraryExamplesGetParams) -> None:
    """Download selected example genomes and generate genome config files."""
    selected = _select_examples(params.example_ids, params.all, params.tag)
    aspera_key = os.fspath(params.aspera_key) if params.aspera_key else None
    method = _resolve_method(params.method, aspera_key)
    root = _target_root(params.mygenomes_library)
    collection_dir = root / COLLECTION_DIR

    logging.info(f"Downloading examples into {collection_dir}")
    plan = []
    for example in selected:
        example_dir = collection_dir / example.example_id
        planned = _planned_downloads(example, example_dir, method)
        if params.dry_run:
            plan.append(_print_plan(example, planned))
            continue

        from wgsextract_cli.core.users_workspace import (
            claim_users_workspace,
            default_mygenomes_library,
        )

        if root == default_mygenomes_library().resolve():
            claim_users_workspace(root.parent)
        example_dir.mkdir(parents=True, exist_ok=True)
        for source, destination, role, transfer_method in planned:
            checkpoint()
            if not params.force and destination.exists():
                verify_if_recorded(destination)
                logging.info(f"Skipping existing {destination}")
                current_result().add_output(destination, role)
                continue
            _download_file(
                source, destination, transfer_method, aspera_key, force=params.force
            )
            current_result().add_output(destination, role)
        _write_genome_config(example, example_dir)
        current_result().add_output(example_dir / GENOME_CONFIG_NAME, "genome_config")
        library = configured_mygenomes_library()
        hint = (
            ""
            if library and Path(library).expanduser().resolve() == root
            else " after setting "
            + tomli_w.dumps({"mygenomes_library": str(root)}).strip()
            + " in config.toml"
        )
        logging.info(
            f"Installed {example.label}. Use --genome "
            f"{COLLECTION_DIR}/{example.example_id}{hint}"
        )
    if params.dry_run:
        current_result().set_details(
            {"collection": str(collection_dir), "examples": plan}
        )


def run_get(params: LibraryExamplesGetParams) -> None:
    """Download the test genome or the chosen examples."""
    if params.test_genome:
        from wgsextract_cli.commands.library.mini_genome import get_test_genome

        get_test_genome(params)
    else:
        run_download(params)


def run_remove(params: LibraryExamplesRemoveParams) -> None:
    """Remove the test genome."""
    from wgsextract_cli.commands.library.mini_genome import remove_test_genome

    remove_test_genome(params)


def _handler(
    cls: type[Params], impl: Callable[..., None]
) -> Callable[[argparse.Namespace], None]:
    run = cli_handler(cls, impl)

    def handler(args: argparse.Namespace) -> None:
        # As `ref status`: only an explicit --ref outranks config reference_library.
        if "ref" not in getattr(args, "_explicit_dests", set()):
            args.ref = None
        run(args)

    return handler


cmd_list = _handler(LibraryExamplesListParams, run_list)
cmd_get = _handler(LibraryExamplesGetParams, run_get)
cmd_remove = _handler(LibraryExamplesRemoveParams, run_remove)
