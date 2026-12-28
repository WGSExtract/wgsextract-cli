"""Result cards: one run's result as a self-contained page to view, print or share.

``--card`` (or ``result_card = true`` in config.toml) writes ``<name>.card.html``
beside the run's manifest. The card shows what the CLI printed, the metrics,
warnings and outputs, and the provenance a reader needs to trust it: the
WGS Extract and tool versions, the input file and its fingerprint, the
reference build and when it ran. It names files without their folders, so it
can be shared without revealing the user's directory layout; the manifest keeps
the full paths. The page has no scripts and loads nothing, so it opens offline
in any browser and in a sandboxed frame.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import threading
import weakref
from collections.abc import Iterable
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Final
from urllib.parse import quote, urlsplit

from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.builds import display_build
from wgsextract_cli.core.constants import MODEL_TAGS_BY_CODE, REF_GENOME_FILENAMES
from wgsextract_cli.core.download_progress import format_bytes
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.output_location import reports_dir_for
from wgsextract_cli.core.read_scope import may_follow
from wgsextract_cli.core.results import (
    FINGERPRINT_PREFIX,
    MANIFEST_SUFFIX,
    CommandResult,
    FileRecord,
    manifest_base_dir,
    manifest_dir_for,
)
from wgsextract_cli.core.utils import WGSExtractError

CARD_SUFFIX: Final = ".card.html"
FAILED_MANIFEST: Final = ".failed" + MANIFEST_SUFFIX
CARD_ROLE: Final = "result_card"
NO_CARD: Final = "No result card: this run reads no sample and has no outputs."

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Where an absolute POSIX or Windows path may start.
_PATH_START = re.compile(r"(?<![\w:/.~])(?:[A-Za-z]:)?[\\/](?=[^\s/\\])")
# Characters a path in printed text can end before (spaces may be inside one).
_PATH_ENDS = frozenset(" \t'\"<>|,;:)")
_URL = re.compile(r"[A-Za-z][\w+.-]*://[^\s'\"<>]+")
_STATUS_LABEL = {"ok": "Completed", "failed": "Failed", "cancelled": "Cancelled"}
_CARD_HTML_LOCK = threading.Lock()
_CARD_HTML: dict[int, str] = {}
_CARD_TITLE: dict[int, str] = {}


def _drop_card_html(key: int) -> None:
    with _CARD_HTML_LOCK:
        _CARD_HTML.pop(key, None)
        _CARD_TITLE.pop(key, None)


def set_card_html(result: CommandResult, html_fragment: str) -> None:
    """Attach rich static HTML body for ``result``'s card (not serialized to JSON).

    Callers must HTML-escape all dynamic values, omit scripts/external loads
    (matching the card CSP), and use basenames rather than local directory paths.
    """
    key = id(result)
    with _CARD_HTML_LOCK:
        is_new = key not in _CARD_HTML and key not in _CARD_TITLE
        _CARD_HTML[key] = html_fragment
    if is_new:
        weakref.finalize(result, _drop_card_html, key)


def set_card_title(result: CommandResult, title: str) -> None:
    """Name ``result``'s card for its readers (the app's name for the task,
    such as "Ancestral Roots") instead of the CLI command, which then
    appears in the footer."""
    key = id(result)
    with _CARD_HTML_LOCK:
        is_new = key not in _CARD_HTML and key not in _CARD_TITLE
        _CARD_TITLE[key] = title
    if is_new:
        weakref.finalize(result, _drop_card_html, key)


def get_card_title(result: CommandResult) -> str:
    with _CARD_HTML_LOCK:
        return _CARD_TITLE.get(id(result), "")


def get_card_html(result: CommandResult) -> str:
    with _CARD_HTML_LOCK:
        return _CARD_HTML.get(id(result), "")


def card_path(
    result: CommandResult, outdir: str | os.PathLike[str] | None
) -> Path | None:
    """Where this run's card goes: in the output directory with the same stem
    as its manifest (which lives in ``manifests/``).

    A report-only run that reads a sample (``info``) writes no manifest of its
    own; it gets one named after its input and command, so the card always
    has its full-path record in ``manifests/``, in ``outdir`` or, when the
    command has none, where outputs go by default: config.toml's
    output_directory, else ``WGSEv6/`` beside the input. A failed run whose
    input was missing names it after the input it was given. A report-only run
    without an input (``ref status``) is about no sample and gets no card.
    Neither is a server job's card outside the folders the server may use. None
    when there is none."""
    manifest = result.manifest_path()
    if manifest is None:
        from wgsextract_cli.core.config import output_directory

        local = [r.path for r in result.inputs if "://" not in r.path]
        given = result.provenance.params.get("input")
        if not local and result.status != "ok" and isinstance(given, str) and given:
            given = os.path.abspath(os.path.expanduser(given))
            # Not beside an input whose folder doesn't exist either: no folders from a typo.
            if outdir or os.path.isdir(os.path.dirname(given)):
                local = [given]
        folder = (outdir or output_directory(local)) if local else None
        if not folder:
            return None
        name = f"{_input_name(local[0])}_{'_'.join(result.command.split()) or 'wgsextract'}"
        if result.provenance.params.get("detailed") is True:
            name += "_detailed"
        base = Path(folder).expanduser().absolute()
        manifest = manifest_dir_for(base) / (name + MANIFEST_SUFFIX)
    else:
        base = manifest_base_dir(manifest)
        name = manifest.name.removesuffix(MANIFEST_SUFFIX)
    stem = base / name
    card = reports_dir_for(base) / (name + CARD_SUFFIX)
    if not (may_follow(card) and may_follow(manifest)):
        return None
    if _is_result_data(result, card) or _is_result_data(result, manifest):
        logging.warning("Skipping result card: its path or manifest names a data file.")
        return None
    # Pinned: once the card is an output, it mustn't become the manifest's namesake.
    result.set_manifest_stem(stem)
    return card


def publish(result: CommandResult, card: Path | None) -> Path | None:
    """Write the run's manifest, after its card when it has one. The pair is
    written under one lock, kept in this user's WGS Extract state folder and
    named after the card's resolved path, so concurrent runs of a report on
    one sample (``info``) can't leave a card beside another run's manifest,
    whatever their temp folder or a symlink on the way. Without the lock the
    manifest is still written, without a card. A manifest written under the
    output's own name retires a failed attempt's card, as it does the failed
    attempt's manifest."""
    with contextlib.ExitStack() as held:
        if card is not None:
            try:
                from wgsextract_cli.core.last_run import state_directory

                card.parent.mkdir(parents=True, exist_ok=True)
                key = hashlib.sha256(os.fsencode(card.resolve())).hexdigest()[:32]
                locks = state_directory() / "card-locks"
                locks.mkdir(parents=True, exist_ok=True)
                held.enter_context(exclusive_lock(locks / key))
            except (OSError, WGSExtractError) as e:
                logging.warning(f"Could not write the result card: {e}")
                card = None
        if card is not None:
            try:
                write_card(result, card)
            except OSError as e:
                logging.warning(f"Could not write the result card: {e}")
        manifest = result.write_manifest()
    if manifest is not None and not manifest.name.endswith(FAILED_MANIFEST):
        stem = manifest.name.removesuffix(MANIFEST_SUFFIX)
        base_dir = manifest_base_dir(manifest)
        for old_card in (
            reports_dir_for(base_dir) / f"{stem}.failed{CARD_SUFFIX}",
            base_dir / f"{stem}.failed{CARD_SUFFIX}",
        ):
            if not _is_result_data(result, old_card):
                try:
                    old_card.unlink(missing_ok=True)
                except OSError as exc:
                    logging.warning(
                        "Could not remove stale result card %s: %s", old_card, exc
                    )
    return manifest


def _is_result_data(result: CommandResult, path: Path) -> bool:
    try:
        if not path.exists() and not path.is_symlink():
            return False
        resolved = path.resolve()
        for record in (*result.inputs, *result.outputs):
            if "://" in record.path:
                continue
            candidate = Path(record.path)
            if candidate.resolve() == resolved:
                return True
            with contextlib.suppress(OSError):
                if candidate.samefile(path):
                    return True
    except (OSError, RuntimeError):
        # If identity cannot be established, leave the potentially aliased file alone.
        return True
    return False


def write_card(result: CommandResult, path: Path) -> None:
    """Write the card for a finalised ``result`` and list it among its outputs."""
    from wgsextract_cli.core.run_log import is_run_log_path

    if is_run_log_path(path):
        raise FileExistsError(f"{path} is this run's log file; not replacing it.")
    manifest = result.manifest_path()
    html = render_card(
        result,
        manifest_name=manifest.name if manifest else None,
        folder=path.absolute().parent,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_output(path, retire_indexes=False) as staged:
        Path(staged).write_text(html, encoding="utf-8", newline="\n")
    result.add_output(path, CARD_ROLE, kind="html")
    for record in result.outputs:
        if record.role == CARD_ROLE:
            record.refresh()


def render_card(
    result: CommandResult,
    *,
    manifest_name: str | None = None,
    folder: Path | None = None,
) -> str:
    """The card's HTML. File paths appear as names only, except that a pair's
    segments file is linked relative to ``folder``, where the card is saved."""
    provenance = result.provenance
    status = result.status
    command = result.command or "wgsextract"

    facts: list[tuple[str, str]] = []
    for record in result.inputs:
        facts.append((_role_label(record.role), _file_fact(record)))
    if (reference := provenance.reference) is not None:
        name = Path(reference.path).name
        badge = _reference_badge(name, reference.build)
        facts.append(
            (
                "Reference",
                f"{escape(name)}{_muted(badge)}" if badge else escape(name),
            )
        )
    facts.append(("WGS Extract", escape(provenance.version)))
    if provenance.tools:
        tools = ", ".join(
            f"{name} {version}" for name, version in provenance.tools.items()
        )
        facts.append(("Tools", escape(tools)))
    facts.append(("Run", escape(_when(provenance.started, provenance.elapsed_s))))

    body: list[str] = []
    if result.error is not None:
        code = f"<code>{escape(result.error.code)}</code> " if result.error.code else ""
        body.append(
            f'<section class="error"><h2>Error</h2><p>{code}{escape(_private(result.error.message, result))}'
            f"{_doc_link(result.error.doc_url)}</p></section>"
        )
    if result.warnings:
        items = "".join(
            f"<li><code>{escape(w.code)}</code> {escape(_private(w.message, result))}"
            f"{_doc_link(w.doc_url)}</li>"
            for w in result.warnings
        )
        body.append(
            f'<section class="warnings"><h2>Warnings</h2><ul>{items}</ul></section>'
        )
    card_html = get_card_html(result)
    text = _private(_ANSI.sub("", result.text), result).strip("\n")
    if card_html:
        body.append(card_html)
    elif text:
        body.append(f"<section><h2>Result</h2><pre>{escape(text)}</pre></section>")
    if tree_section := _lineage_tree_links(result):
        body.append(tree_section)
    if folder is not None and (segment_section := _segment_links(result, folder)):
        body.append(segment_section)
    if result.metrics:
        rows = _rows(
            (_label(k), _private(_scalar(v), result)) for k, v in result.metrics.items()
        )
        table = f'<table class="facts">{rows}</table>'
        # Printed results usually show the headline numbers already.
        body.append(
            f"<details><summary>Metrics</summary>{table}</details>"
            if (text or card_html)
            else f"<section><h2>Metrics</h2>{table}</section>"
        )
    outputs = [r for r in result.outputs if r.role != CARD_ROLE]
    if outputs:
        rows = "".join(
            f"<tr><td>{escape(Path(r.path).name)}</td><td>{escape(_label(r.role))}</td>"
            f'<td class="num">{escape(_size(r))}</td></tr>'
            for r in outputs
        )
        body.append(
            f'<section><h2>Output files</h2><table class="files">{rows}</table></section>'
        )

    heading = get_card_title(result)
    footer = f"Generated by WGS Extract {escape(provenance.version)}"
    footer += f" (<code>wgsextract {escape(command)}</code>)." if heading else "."
    if manifest_name:
        footer += (
            f" Full paths and options are in <code>{escape(manifest_name)}</code>."
        )
    title = f"{heading or command} · WGS Extract"
    return _PAGE.format(
        title=escape(title),
        version=escape(provenance.version),
        heading=escape(heading) if heading else f"<code>{escape(command)}</code>",
        status=escape(status),
        status_label=escape(_STATUS_LABEL.get(status, status)),
        facts=_rows(facts, escaped=True),
        body="\n".join(body),
        footer=footer,
    )


def _doc_link(url: str | None) -> str:
    if not url:
        return ""
    safe = escape(url)
    return f' <a data-diagnostic-doc href="{safe}" target="_blank" rel="noopener noreferrer">Troubleshooting guide</a>'


def _reference_badge(filename: str, build: str | None) -> str | None:
    """Model code + tag when the reference matches a known catalog FASTA, else Major Build."""
    code = next((c for c, f in REF_GENOME_FILENAMES.items() if f == filename), None)
    if code:
        tag = MODEL_TAGS_BY_CODE.get(code, "")
        return f"{code} [{tag}]" if tag else code
    return display_build(build)


def _input_name(path: str) -> str:
    """The input's name without a compression suffix, keeping its type, so
    ``s.bam`` and ``s.cram`` get cards of their own."""
    name = Path(path).name
    for suffix in (".gz", ".bgz"):
        name = name.removesuffix(suffix)
    return name


def _private(text: str, result: CommandResult) -> str:
    """``text`` without the user's folders: URLs, the run's files, its path
    options as given (missing or relative too) and any other existing path in
    it, reduced to their names; the home folder to ``~``."""
    text = _URL.sub(lambda m: _url_name(m.group(0)), text)
    paths = {r.path for r in (*result.inputs, *result.outputs)}
    if result.provenance.reference is not None:
        paths.add(result.provenance.reference.path)
    for value in result.provenance.params.values():
        if (
            isinstance(value, str)
            and "://" not in value
            and ("/" in value or "\\" in value)
        ):
            paths.update(
                {
                    value,
                    os.path.expanduser(value),
                    os.path.abspath(os.path.expanduser(value)),
                }
            )
    # Existing paths first, each as long as it goes, so a folder that prefixes
    # one doesn't leave its rest; then the given ones that don't exist.
    text = _existing_paths_named(text)
    for path in sorted(paths, key=len, reverse=True):
        if "://" not in path and len(Path(path).parts) > 1 and Path(path).name:
            text = text.replace(path, Path(path).name)
    home = str(Path.home())
    if len(home) > 1:
        text = re.sub(re.escape(home) + r"(?=[\\/\s'\"),;:]|$)", "~", text)
    return text


def _url_name(url: str) -> str:
    """A URL as the name of what it points to: no host, folders or query."""
    trailing = url[len(url.rstrip(".,;:)")) :]
    name = Path(urlsplit(url.rstrip(".,;:)")).path).name
    return (name or "URL") + trailing


def _existing_paths_named(text: str) -> str:
    """``text`` with each path that exists on this computer, spaces and all,
    reduced to its name: at each place a path may start, the longest stretch
    of that line, ending before a space or punctuation, that exists."""
    parts: list[str] = []
    done = 0
    for start in _PATH_START.finditer(text):
        if start.start() < done:
            continue
        line_end = text.find("\n", start.start())
        line_end = len(text) if line_end < 0 else line_end
        ends = [
            e
            for e in range(start.end(), line_end + 1)
            if e == line_end or text[e] in _PATH_ENDS
        ][:64]
        for end in reversed(ends):
            candidate = text[start.start() : end].rstrip(".")
            try:
                found = len(Path(candidate).parts) > 2 and Path(candidate).exists()
            except (OSError, ValueError):
                found = False
            if found:
                parts += [text[done : start.start()], Path(candidate).name]
                done = start.start() + len(candidate)
                break
    return "".join(parts) + text[done:]


def _file_fact(record: FileRecord) -> str:
    parts = [
        escape(Path(record.path).name)
        if "://" not in record.path
        else escape(_url_name(record.path))
    ]
    detail = [_size(record)] if record.size_bytes is not None else []
    if record.fingerprint:
        # Enough of the fingerprint to match a file by eye; the manifest has it all.
        detail.append(
            "fingerprint " + record.fingerprint.removeprefix(FINGERPRINT_PREFIX)[:12]
        )
    if detail:
        parts.append(_muted(" · ".join(detail)))
    return "".join(parts)


def _muted(text: str | None) -> str:
    return f' <span class="muted">{escape(text or "")}</span>'


def _rows(pairs: Iterable[tuple[str, str]], *, escaped: bool = False) -> str:
    return "".join(
        f"<tr><th>{escape(key)}</th><td>{value if escaped else escape(value)}</td></tr>"
        for key, value in pairs
    )


def _role_label(role: str) -> str:
    return "Input" if role == "input" else _label(role)


_ACRONYMS: Final = {
    "bam", "bed", "cram", "csv", "dna", "fastq", "html", "id", "json", "mt",
    "pgs", "r1", "r2", "sv", "tsv", "vcf",
}  # fmt: skip


def _label(key: str) -> str:
    """``mt_bam`` -> ``MT BAM``, ``snps`` -> ``SNPs``, ``avg_depth`` -> ``Avg depth``."""
    words = [
        "SNPs" if w == "snps" else w.upper() if w in _ACRONYMS else w
        for w in key.replace("_", " ").split()
    ]
    text = " ".join(words)
    return text[:1].upper() + text[1:]


def _scalar(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:,.4g}" if abs(value) < 1e6 else f"{value:,.0f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def _size(record: FileRecord) -> str:
    if record.kind == "directory":
        return "folder"
    return format_bytes(record.size_bytes) if record.size_bytes is not None else "—"


def _when(started: str, elapsed_s: float) -> str:
    try:
        moment = datetime.fromisoformat(started.replace("Z", "+00:00"))
        stamp = moment.strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        stamp = started
    if elapsed_s < 60:
        took = f"{elapsed_s:.1f} s"
    elif elapsed_s < 3600:
        took = f"{elapsed_s / 60:.1f} min"
    else:
        took = f"{elapsed_s / 3600:.1f} h"
    return f"{stamp}, took {took}"


def _segment_links(result: CommandResult, folder: Path) -> str:
    """Each compared pair of samples and its segments file."""
    rows = []
    for record in result.outputs:
        metrics = record.metrics
        if record.role != "segments" or "sample_a" not in metrics:
            continue
        target = Path(os.path.relpath(record.path, folder)).as_posix()
        rows.append(
            f"<tr><td>{escape(str(metrics['sample_a']))} / "
            f"{escape(str(metrics['sample_b']))}</td>"
            f'<td class="num">{escape(_scalar(metrics.get("rows")))}</td>'
            f'<td class="num">{escape(_scalar(metrics.get("total_cm")))}</td>'
            f'<td><a href="{escape(quote(target), quote=True)}">'
            f"{escape(Path(record.path).name)}</a></td></tr>"
        )
    if not rows:
        return ""
    return (
        '<section><h2>Shared segments by pair</h2><div class="table-wrap">'
        '<table class="data-table"><thead><tr><th>Pair</th>'
        '<th class="num">Segments</th><th class="num">Total cM (linear)</th>'
        f"<th>File</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        "</section>"
    )


def _lineage_tree_links(result: CommandResult) -> str:
    """Public tree calls and links for a completed Y-DNA or mtDNA haplogroup run."""
    if result.status != "ok" or result.command not in {"lineage y", "lineage mt"}:
        return ""
    from wgsextract_cli.core.lineage_links import (
        candidate_link_target,
        link_target,
        tree_links,
        tree_links_for,
    )

    mitochondrial = result.command == "lineage mt"
    tree_calls = (
        result.details.get("tree_calls") if isinstance(result.details, dict) else None
    )
    if isinstance(tree_calls, list) and tree_calls:
        algorithm = (
            (result.details or {}).get("algorithm") if not mitochondrial else None
        )
        score_based = algorithm in {"clade-finder", "callysnps"}
        score_header = (
            "Quality" if mitochondrial else "Score" if score_based else "QC Score"
        )
        rows_html: list[str] = []
        for entry in tree_calls:
            if not isinstance(entry, dict):
                continue
            tree_id = str(entry.get("id") or "")
            tree_name = str(entry.get("name") or tree_id)
            version = str(entry.get("version") or "")
            label = f"{tree_name} ({version})" if version else tree_name
            hg = str(entry.get("haplogroup") or "NA")
            marker = entry.get("haplogroup_marker")
            hg_display = (
                f"{hg} ({marker})"
                if not mitochondrial and marker and str(marker) not in {"", "NA", hg}
                else hg
            )
            score_value = entry.get(
                "quality" if mitochondrial else "score" if score_based else "qc_score"
            )
            score = (
                str(score_value)
                if score_value is not None and score_value != ""
                else "—"
            )
            if score_based:
                candidates = [
                    c for c in entry.get("candidates", []) if isinstance(c, dict)
                ]
                hg_display = (
                    ", ".join(str(c.get("haplogroup") or "NA") for c in candidates)
                    or "NA"
                )
                links = [
                    link
                    for candidate in candidates
                    for link in tree_links_for(
                        tree_id, candidate_link_target(candidate, tree_id=tree_id)
                    )
                ]
            else:
                target = link_target(
                    hg, marker=marker, mitochondrial=mitochondrial, tree_id=tree_id
                )
                links = tree_links_for(tree_id, target, mitochondrial=mitochondrial)
            anchors = " · ".join(
                f'<a data-lineage-link href="{escape(url, quote=True)}" target="_blank" '
                f'rel="noopener noreferrer">{escape(text)}</a>'
                for text, url in links
            )
            rows_html.append(
                f"<tr><td>{escape(label)}</td><td><code>{escape(hg_display)}</code></td>"
                f'<td class="num">{escape(score)}</td><td>{anchors or "—"}</td></tr>'
            )
        if rows_html:
            return (
                '<section class="lineage-links"><h2>Haplogroups by tree</h2>'
                '<div class="table-wrap"><table class="data-table">'
                f"<thead><tr><th>Tree</th><th>Haplogroup</th>"
                f'<th class="num">{score_header}</th><th>Public tree</th></tr></thead>'
                f"<tbody>{''.join(rows_html)}</tbody></table></div></section>"
            )

    target = link_target(
        result.metrics.get("haplogroup"),
        marker=result.metrics.get("haplogroup_marker"),
        mitochondrial=mitochondrial,
    )
    links = tree_links(target, mitochondrial=mitochondrial)
    if not links:
        return ""
    anchors = " · ".join(
        f'<a data-lineage-link href="{escape(url, quote=True)}" target="_blank" '
        f'rel="noopener noreferrer">{escape(label)}</a>'
        for label, url in links
    )
    return (
        f'<section class="lineage-links"><h2>Public trees</h2>'
        f'<p class="tree-links">{anchors}</p></section>'
    )


_PAGE: Final = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="color-scheme" content="light dark">
<meta name="generator" content="wgsextract {version}">
<title>{title}</title>
<style>
:root {{
  --bg: #f4f5f7; --card: #ffffff; --ink: #1d2330; --muted: #5d6677;
  --line: #dde1e8; --accent: #2457a6; --code-bg: #f6f7f9; --row-alt: #f8f9fb; --total-bg: #eef3fb;
  --ok: #1f7a4a; --failed: #b42318; --cancelled: #8a6100;
  --warn-bg: #fff7e0; --warn-line: #e8c76a; --error-bg: #fdecea; --error-line: #f1a39b;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #14171c; --card: #1d2128; --ink: #e6e9ef; --muted: #9aa3b2;
    --line: #333a45; --accent: #7aa7f0; --code-bg: #171a20; --row-alt: #222730; --total-bg: #222d40;
    --ok: #5cc98d; --failed: #ff8a80; --cancelled: #e5b94e;
    --warn-bg: #2e2714; --warn-line: #6b5a24; --error-bg: #34191a; --error-line: #7a3530;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0; padding: 24px 16px; background: var(--bg); color: var(--ink);
  font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
}}
main {{
  max-width: 980px; margin: 0 auto; background: var(--card);
  border: 1px solid var(--line); border-radius: 10px; overflow: hidden;
}}
header {{
  display: flex; align-items: baseline; justify-content: space-between; gap: 12px;
  padding: 16px 20px; border-bottom: 3px solid var(--accent);
}}
.brand {{ font-weight: 600; color: var(--accent); letter-spacing: .02em; }}
h1 {{ margin: 2px 0 0; font-size: 20px; font-weight: 600; }}
h1 code {{ font-size: inherit; }}
.status {{ font-weight: 600; white-space: nowrap; }}
.status.ok {{ color: var(--ok); }} .status.failed {{ color: var(--failed); }}
.status.cancelled {{ color: var(--cancelled); }}
.content {{ padding: 4px 20px 16px; }}
h2 {{ font-size: 13px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); margin: 18px 0 8px; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ text-align: left; vertical-align: top; padding: 4px 0; border-bottom: 1px solid var(--line); }}
th {{ font-weight: 500; color: var(--muted); width: 9.5em; padding-right: 12px; }}
.files td {{ padding-right: 12px; overflow-wrap: anywhere; }}
.num {{ text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }}
.facts td {{ overflow-wrap: anywhere; }}
.raw-summary-facts th {{ width: 22em; }}
.muted {{ color: var(--muted); }}
.muted-note {{ margin: 0 0 8px; font-size: 12px; color: var(--muted); }}
.table-wrap {{ overflow-x: auto; }}
.data-table {{ font-size: 13px; }}
.data-table th, .data-table td {{
  width: auto; padding: 5px 8px; border-bottom: 1px solid var(--line); text-align: left; white-space: nowrap;
}}
.data-table th.num, .data-table td.num {{ text-align: right; }}
.data-table th {{ font-weight: 600; color: var(--muted); background: var(--code-bg); }}
.data-table tbody tr:nth-child(even) {{ background: var(--row-alt); }}
.data-table tbody tr.total-row {{ background: var(--total-bg); font-weight: 600; }}
.allele-code code {{ font-weight: 600; background: var(--code-bg); padding: 1px 5px; border-radius: 4px; }}
.allele-grid td:nth-child(2n):not(:last-child),
.allele-grid th:nth-child(2n):not(:last-child) {{
  border-right: 1px solid var(--line); padding-right: 14px;
}}
a[data-diagnostic-doc], a[data-lineage-link], button.doc-link {{
  color: var(--accent); text-decoration: underline; text-underline-offset: 2px;
}}
.tree-links {{ margin: 0; }}
button.doc-link {{
  border: 0; background: none; font: inherit; padding: 0; cursor: pointer; text-align: inherit;
}}
code, pre {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 13px; }}
pre {{
  margin: 0; padding: 12px 14px; background: var(--code-bg); border: 1px solid var(--line);
  border-radius: 6px; white-space: pre-wrap; overflow-wrap: anywhere;
}}
details {{ margin-top: 14px; }}
summary {{ cursor: pointer; color: var(--muted); font-size: 13px; text-transform: uppercase; letter-spacing: .06em; }}
.warnings, .error {{ border-radius: 6px; padding: 2px 14px 8px; margin-top: 14px; }}
.warnings {{ background: var(--warn-bg); border: 1px solid var(--warn-line); }}
.error {{ background: var(--error-bg); border: 1px solid var(--error-line); }}
.warnings h2, .error h2 {{ margin-top: 10px; }}
.warnings ul {{ margin: 0; padding-left: 18px; }}
.error p {{ margin: 0; white-space: pre-wrap; }}
footer {{ padding: 10px 20px; border-top: 1px solid var(--line); color: var(--muted); font-size: 12px; }}
@media print {{
  body {{ background: #fff; padding: 0; }}
  main {{ border: none; }}
}}
</style>
</head>
<body>
<main>
<header>
<div><div class="brand">WGS Extract</div><h1>{heading}</h1></div>
<div class="status {status}">{status_label}</div>
</header>
<div class="content">
<table class="facts">{facts}</table>
{body}
</div>
<footer>{footer}</footer>
</main>
</body>
</html>
"""
