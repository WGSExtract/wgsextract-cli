"""Semantic delta between two runs' result manifests (#1179).

Compares what two runs found, not their bytes: findings are matched by a
stable identity (section plus variant, or section plus label), and timestamps,
ordering, paths and generated files are ignored. A section whose run failed
or didn't run in either report is not compared, so its findings never show
as added or removed. Resource release changes are listed beside finding
changes as an association; the delta doesn't establish cause.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.core import resource_releases
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.chromosomes import strip_chr_prefix
from wgsextract_cli.core.delta_documents import (
    ChangeArea,
    DeltaChangeDocument,
    DeltaDocument,
    DeltaFindingDocument,
    DeltaFindingStateDocument,
    DeltaReleaseDocument,
    DeltaRunDocument,
    DeltaSectionDocument,
    DeltaSummaryDocument,
    FindingChange,
    ReleaseChange,
)
from wgsextract_cli.core.dependency_checks import reported_tool_version
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.provenance_records import ResourceRecord
from wgsextract_cli.core.release_recheck import load_manifest

SCHEMA: Literal["wgsextract.delta/1"] = "wgsextract.delta/1"
REPORT_SCHEMA = "wgsextract.report/1"
NOT_DIAGNOSIS = (
    "Technical results, not diagnosis. Confirm any finding with an accredited "
    "clinical laboratory before acting on it."
)
_LIMITATIONS = (
    "Release changes are shown beside finding changes as an association; the "
    "delta does not establish that a release change caused a finding change.",
    "A ClinVar finding added after a ClinVar update may be a reclassified call "
    "or a newly called variant: a report lists only P/LP calls, so the earlier "
    "one does not show whether the call was there.",
    "A section that failed or did not run in either report is not compared; "
    "its findings are not reported as added or removed.",
    "Each change carries the confidence label and disclaimer of the finding as "
    "reported; see docs/personal-report.md for what they mean.",
)


def _report(
    document: Mapping[str, Any], path: Path | None = None
) -> Mapping[str, Any] | None:
    command = str(document.get("command") or "")
    details = document.get("details")
    if command == "report":
        target = str(path) if path is not None else "PATH"
        raise CodedError(
            "unsupported_schema",
            "This personal-report manifest still records the retired command "
            f"'report'; run 'wgsextract library migrate {target}' first so "
            "report diff can compare its findings.",
        )
    if command != "report make":
        return None
    if not isinstance(details, Mapping) or details.get("schema") != REPORT_SCHEMA:
        raise CodedError(
            "unsupported_schema",
            "A report manifest's details are not a wgsextract.report/1 document "
            f"(schema {details.get('schema') if isinstance(details, Mapping) else None!r}).",
        )
    return details


def _sample(
    document: Mapping[str, Any], report: Mapping[str, Any] | None
) -> str | None:
    if report is not None:
        return (report.get("sample") or {}).get("name")
    selected = (document.get("metrics") or {}).get("sample")
    if isinstance(selected, str) and selected:
        return selected
    for record in document.get("inputs") or []:
        if isinstance(record, Mapping) and record.get("role") in ("input", "vcf_input"):
            return Path(str(record.get("path") or "")).name or None
    return None


def _build(
    path: Path,
    document: Mapping[str, Any],
    report: Mapping[str, Any] | None,
    resources: Sequence[ResourceRecord],
) -> str | None:
    """The run's reference build. Every section, the reference and each
    resource that names a build must agree: a run mixing builds is refused."""
    found: list[tuple[str, object]] = []
    if report is not None:
        sections = report.get("sections") or {}
        found += [
            (n, (sections.get(n) or {}).get("build"))
            for n in ("clinvar", "acmg_research")
        ]
        found += [
            ("overview", f.get("value"))
            for f in (sections.get("overview") or {}).get("facts") or []
            if isinstance(f, Mapping) and f.get("name") == "build"
        ]
    reference = (document.get("provenance") or {}).get("reference") or {}
    found.append(("reference", reference.get("build")))
    found += [(f"resource {r.id}", r.build) for r in resources]
    builds = [
        (where, build)
        for where, value in found
        if isinstance(value, str) and (build := canonical_build(value))
    ]
    if len({build for _, build in builds}) > 1:
        evidence = ", ".join(f"{where} {build}" for where, build in builds)
        raise CodedError(
            "delta_build_mismatch",
            f"{path} mixes reference builds ({evidence}); its positions can't be "
            "compared with another run's.",
        )
    return builds[0][1] if builds else None


def _run(
    path: Path, document: Mapping[str, Any], report: Mapping[str, Any] | None
) -> tuple[DeltaRunDocument, list[ResourceRecord] | None]:
    resources = resource_releases.manifest_resources(document)
    provenance = document.get("provenance") or {}
    return (
        DeltaRunDocument(
            manifest=str(path),
            command=str(document.get("command") or ""),
            status=str(document.get("status") or ""),
            finished=provenance.get("finished") or None,
            version=provenance.get("version") or None,
            sample=_sample(document, report),
            build=_build(path, document, report, resources or []),
            resources_recorded=resources is not None,
        ),
        resources,
    )


def _check_compatible(before: DeltaRunDocument, after: DeltaRunDocument) -> None:
    if before["command"] != after["command"]:
        raise CodedError(
            "delta_command_mismatch",
            f"Cannot compare a '{before['command']}' run with a '{after['command']}' "
            "run; give two manifests of the same command.",
        )
    if before["sample"] and after["sample"] and before["sample"] != after["sample"]:
        raise CodedError(
            "delta_sample_mismatch",
            f"The runs are of different samples ({before['sample']} and "
            f"{after['sample']}); a delta compares two runs of one sample.",
        )
    if before["build"] and after["build"] and before["build"] != after["build"]:
        raise CodedError(
            "delta_build_mismatch",
            f"The runs are on different reference builds ({before['build']} and "
            f"{after['build']}); their positions and findings aren't comparable.",
        )


def _releases(
    before: Sequence[ResourceRecord] | None, after: Sequence[ResourceRecord] | None
) -> list[DeltaReleaseDocument]:
    if before is None or after is None:
        return []
    old = {r.key(): r for r in before}
    new = {r.key(): r for r in after}
    changes: list[DeltaReleaseDocument] = []
    for key in sorted(old.keys() | new.keys(), key=str):
        a, b = old.get(key), new.get(key)
        either = b or a
        assert either is not None
        if a is None:
            change: ReleaseChange = "added"
        elif b is None:
            change = "removed"
        elif a.release and b.release:
            change = (
                "changed"
                if a.release != b.release
                else "same"
                if a.fingerprint == b.fingerprint
                else "content_changed"
            )
        else:
            change = (
                "same"
                if a.fingerprint and a.fingerprint == b.fingerprint
                else "unknown"
            )
        changes.append(
            DeltaReleaseDocument(
                id=either.id,
                name=either.name,
                build=either.build,
                before=a.release if a else None,
                after=b.release if b else None,
                change=change,
            )
        )
    return changes


def _finding_key(finding: Mapping[str, Any]) -> str:
    variant = finding.get("variant")
    # A structural variant's end is only in its label (symbolic ALT, no REF).
    if (
        isinstance(variant, Mapping)
        and variant.get("pos") is not None
        and not str(variant.get("alt") or "").startswith("<")
    ):
        chrom = str(variant.get("chrom") or "")
        chrom = strip_chr_prefix(chrom, ignore_case=True)
        return f"{chrom}:{variant['pos']}:{variant.get('ref') or ''}:{variant.get('alt') or ''}"
    return str(finding.get("label") or "")


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _phase_set(finding: Mapping[str, Any]) -> tuple[str, str] | None:
    """(chrom, PS), with one implicit set per contig when PS is missing."""
    variant = _mapping(finding.get("variant"))
    genotype = str(variant.get("genotype") or "")
    # Only use implicit phase where the report records phase-set information.
    if "|" not in genotype or "/" in genotype or "phase_set" not in variant:
        return None
    phase_set = str(variant.get("phase_set") or "")
    chrom = str(variant.get("chrom") or "")
    return strip_chr_prefix(chrom, ignore_case=True), (
        "" if phase_set == "." else phase_set
    )


def _alleles(genotype: str | None) -> tuple[str, ...] | None:
    return tuple(sorted(genotype.replace("|", "/").split("/"))) if genotype else None


def _state(
    finding: Mapping[str, Any], phased_with: list[str]
) -> DeltaFindingStateDocument:
    variant = _mapping(finding.get("variant"))
    evidence = _mapping(variant.get("clinical_evidence"))
    pgx = _mapping(finding.get("pgx"))
    return DeltaFindingStateDocument(
        value=str(finding.get("value") or ""),
        detail=finding.get("detail"),
        genotype=variant.get("genotype"),
        zygosity=variant.get("zygosity"),
        confidence=str(finding.get("confidence") or "not_assessed"),
        confidence_reasons=sorted(
            str(r) for r in finding.get("confidence_reasons") or []
        ),
        review_status=evidence.get("review_status"),
        stars=evidence.get("stars"),
        conflict=evidence.get("conflict"),
        conflict_evidence=evidence.get("conflict_evidence"),
        phased_with=phased_with,
        pgx_status=pgx.get("status"),
    )


def _result(finding: Mapping[str, Any]) -> object:
    """What a non-variant finding found: a PharmCAT call's candidate
    diplotypes and phenotypes as a set, so reordering them changes nothing."""
    pgx = _mapping(finding.get("pgx"))
    alternatives = pgx.get("alternatives")
    if alternatives:
        return {
            (str(a.get("diplotype")), str(a.get("phenotype")))
            for a in map(_mapping, alternatives)
        }, pgx.get("phenotype_consistent")
    return finding.get("value"), finding.get("detail")


def _kinds(
    fa: Mapping[str, Any],
    fb: Mapping[str, Any],
    a: DeltaFindingStateDocument,
    b: DeltaFindingStateDocument,
    *,
    phase_changed: bool,
) -> list[FindingChange]:
    kinds: list[FindingChange] = []
    variant = isinstance(fb.get("variant"), Mapping)
    # Copy labels are local to a phase set. Compare the alleles and the
    # relationships between findings, not the order of the GT tokens.
    if variant and (
        _alleles(a["genotype"]) != _alleles(b["genotype"])
        or a["zygosity"] != b["zygosity"]
        or phase_changed
    ):
        kinds.append("genotype_changed")
    review_changed = (
        a["review_status"],
        a["stars"],
        a["conflict"],
        a["conflict_evidence"],
    ) != (b["review_status"], b["stars"], b["conflict"], b["conflict_evidence"])
    if variant and a["value"] != b["value"]:
        kinds.append("reclassified")
    # A variant's detail is its evidence (condition, criteria, transcript,
    # consequence, population frequency) beside the review it restates.
    elif (
        (a["detail"] != b["detail"] and not review_changed)
        if variant
        else _result(fa) != _result(fb)
    ):
        kinds.append("result_changed")
    if review_changed:
        kinds.append("review_changed")
    if (a["confidence"], a["confidence_reasons"]) != (
        b["confidence"],
        b["confidence_reasons"],
    ):
        kinds.append("confidence_changed")
    if a["pgx_status"] != b["pgx_status"]:
        kinds.append("ambiguity_changed")
    return kinds


def _matching_content(finding: Mapping[str, Any]) -> tuple[dict[str, object], object]:
    state = _state(finding, [])
    return {**state, "genotype": _alleles(state["genotype"])}, _result(finding)


def _keyed(
    findings: Sequence[Any],
    previous: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Mapping[str, Any]]:
    # Reserve the old keys of unchanged findings before assigning duplicate
    # suffixes to changes. Otherwise a reorder or removal shifts every match.
    available: dict[str, list[str]] = {}
    matches: dict[int, str] = {}
    if previous:
        for key, old in previous.items():
            available.setdefault(_finding_key(old), []).append(key)
        for i, finding in enumerate(findings):
            if not isinstance(finding, Mapping):
                continue
            keys = available.get(_finding_key(finding), [])
            content = _matching_content(finding)
            for key in keys:
                if _matching_content(previous[key]) == content:
                    matches[i] = key
                    keys.remove(key)
                    break
    reserved = set(matches.values())
    keyed: dict[str, Mapping[str, Any]] = {}
    for i, finding in enumerate(findings):
        if not isinstance(finding, Mapping):
            continue
        if i in matches:
            keyed[matches[i]] = finding
            continue
        base = key = _finding_key(finding)
        n = 1
        while key in keyed or key in reserved:
            n += 1
            key = f"{base}#{n}"
        keyed[key] = finding
    return keyed


_PhaseLinks = dict[str, tuple[tuple[str, str], ...]]
_PhasedCalls = dict[str, tuple[tuple[str, str], list[str]]]


def _phased_calls(keyed: Mapping[str, Mapping[str, Any]]) -> _PhasedCalls:
    return {
        key: (phase_set, str(_mapping(finding.get("variant"))["genotype"]).split("|"))
        for key, finding in keyed.items()
        if (phase_set := _phase_set(finding)) is not None
    }


def _phase_links(calls: _PhasedCalls) -> dict[str, _PhaseLinks]:
    """Allele pairs on shared copies, independent of phase-set and copy labels."""
    groups: dict[tuple[tuple[str, str], int], list[str]] = {}
    for key, (phase_set, alleles) in calls.items():
        groups.setdefault((phase_set, len(alleles)), []).append(key)
    return {
        key: {
            other: tuple(sorted(zip(calls[key][1], calls[other][1], strict=True)))
            for other in members
            if other != key
        }
        for members in groups.values()
        for key in members
    }


def _polyploid_phase_changes(
    before: _PhasedCalls, after: _PhasedCalls, comparable: set[str]
) -> set[str]:
    # Pairwise phase is sufficient for diploid calls, but not for polyploid
    # calls. Compare all shared loci that stay together in each report.
    groups: dict[tuple[tuple[str, str], tuple[str, str], int], list[str]] = {}
    for key in sorted(comparable & before.keys() & after.keys()):
        (block_a, alleles_a), (block_b, _) = before[key], after[key]
        if len(alleles_a) > 2 and len(set(alleles_a)) > 1:
            groups.setdefault((block_a, block_b, len(alleles_a)), []).append(key)

    def haplotypes(calls: _PhasedCalls, members: list[str]) -> list[tuple[str, ...]]:
        return sorted(zip(*(calls[key][1] for key in members), strict=True))

    return {
        key
        for members in groups.values()
        if len(members) > 2
        and haplotypes(before, members) != haplotypes(after, members)
        for key in members
    }


def _phase_partners(links: _PhaseLinks) -> list[str]:
    return [
        f"{other} "
        + (
            "cis"
            if any(a not in ("0", ".") and b not in ("0", ".") for a, b in pairs)
            else "trans"
        )
        for other, pairs in sorted(links.items())
    ]


def _same_alleles(fa: Mapping[str, Any], fb: Mapping[str, Any]) -> bool:
    return _alleles(_mapping(fa.get("variant")).get("genotype")) == _alleles(
        _mapping(fb.get("variant")).get("genotype")
    )


def _gene_text(gene: Mapping[str, Any] | None) -> str | None:
    if gene is None:
        return None
    return (
        ", ".join(f"{k} {gene[k]}" for k in ("status", "phase") if gene.get(k))
        or "no status"
    )


def _genes(section: Mapping[str, Any]) -> dict[str, str | None]:
    """A gene section's interpretation of each gene: status and phase."""
    return {
        str(g.get("gene")): _gene_text(g)
        for g in section.get("genes") or []
        if isinstance(g, Mapping) and g.get("gene")
    }


def _sources(section: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    """{command: (manifest, status)} of a report section's source runs."""
    return {
        str(s.get("command")): (
            str(s.get("manifest") or ""),
            str(s.get("status")),
        )
        for s in section.get("sources") or []
        if isinstance(s, Mapping) and s.get("command")
    }


def _command_of(
    finding: Mapping[str, Any], sources: Mapping[str, tuple[str, str]]
) -> str | None:
    """The command of the run a finding's evidence came from."""
    manifest = _mapping(finding.get("evidence")).get("manifest")
    return next((c for c, (m, _) in sources.items() if m and m == manifest), None)


def _sections(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    releases: Sequence[DeltaReleaseDocument],
) -> tuple[list[DeltaSectionDocument], list[DeltaChangeDocument]]:
    """The compared sections, and the changes of their source runs' status
    and of their genes' interpretation."""
    changed = {r["id"] for r in releases if r["change"] not in ("same",)}
    old, new = before.get("sections") or {}, after.get("sections") or {}
    sections: list[DeltaSectionDocument] = []
    changes: list[DeltaChangeDocument] = []
    for name in [*old, *(n for n in new if n not in old)]:
        a, b = old.get(name) or {}, new.get(name) or {}
        status_a, status_b = a.get("status"), b.get("status")
        # A section can stay ok when one of its sources fails.
        sources_a, sources_b = _sources(a), _sources(b)
        commands = sorted(sources_a.keys() | sources_b.keys())
        change_start = len(changes)
        for command in commands:
            source_a = sources_a.get(command, ("", None))[1]
            source_b = sources_b.get(command, ("", None))[1]
            if source_a != source_b:
                changes.append(
                    DeltaChangeDocument(
                        area="status",
                        key=f"{name} {command}",
                        before=source_a,
                        after=source_b,
                    )
                )
        genes_a, genes_b = _genes(a), _genes(b)
        if (
            not (a.get("findings") or b.get("findings"))
            and genes_a == genes_b
            and status_a == status_b
            and len(changes) == change_start
        ):
            continue
        section = DeltaSectionDocument(
            section=name,
            title=str(b.get("title") or a.get("title") or name),
            before_status=status_a,
            after_status=status_b,
            compared=status_a == status_b == "ok",
            not_compared=[],
            note=None,
            unchanged=0,
            findings=[],
        )
        sections.append(section)
        if not section["compared"]:
            section["note"] = (
                f"Not compared: the section is {str(status_a or 'absent').replace('_', ' ')} "
                f"in the earlier report and {str(status_b or 'absent').replace('_', ' ')} in "
                "the later one; its findings are not reported as added or removed."
            )
            continue
        related = sorted(
            changed & set(resource_releases.SECTION_RESOURCES.get(name, ()))
        )
        for gene in sorted(genes_a.keys() | genes_b.keys()):
            if genes_a.get(gene) != genes_b.get(gene):
                changes.append(
                    DeltaChangeDocument(
                        area="gene",
                        key=f"{name} {gene}",
                        before=genes_a.get(gene),
                        after=genes_b.get(gene),
                    )
                )
        skipped = [
            command
            for command in commands
            if sources_a.get(command, ("", None))[1] != "ok"
            or sources_b.get(command, ("", None))[1] != "ok"
        ]
        section["not_compared"] = skipped
        if skipped:
            section["note"] = (
                f"Not compared: {', '.join(skipped)}, which failed or did not run "
                "in one of the reports; its findings are not reported as added "
                "or removed."
            )
        before_findings = _keyed(a.get("findings") or [])
        after_findings = _keyed(b.get("findings") or [], before_findings)
        calls_a, calls_b = _phased_calls(before_findings), _phased_calls(after_findings)
        phase_a, phase_b = _phase_links(calls_a), _phase_links(calls_b)
        # A partner that disappeared or changed alleles is not evidence that
        # the surviving finding changed phase.
        comparable = {
            key
            for key in before_findings.keys() & after_findings.keys()
            if _same_alleles(before_findings[key], after_findings[key])
        }
        polyploid_changed = _polyploid_phase_changes(calls_a, calls_b, comparable)
        for key in [
            *before_findings,
            *(k for k in after_findings if k not in before_findings),
        ]:
            fa, fb = before_findings.get(key), after_findings.get(key)
            shown = fb or fa
            assert shown is not None
            if (fa is None or fb is None) and _command_of(
                shown, sources_b if fb else sources_a
            ) in skipped:
                continue
            links_a, links_b = phase_a.get(key, {}), phase_b.get(key, {})
            sa = _state(fa, _phase_partners(links_a)) if fa else None
            sb = _state(fb, _phase_partners(links_b)) if fb else None
            if fa is None or sa is None:
                kinds: list[FindingChange] = ["added"]
            elif fb is None or sb is None:
                kinds = ["removed"]
            else:
                phase_changed = key in polyploid_changed or any(
                    links_a.get(other) != links_b.get(other)
                    for other in (links_a.keys() | links_b.keys()) & comparable
                )
                kinds = _kinds(fa, fb, sa, sb, phase_changed=phase_changed)
            if not kinds:
                section["unchanged"] += 1
                continue
            section["findings"].append(
                DeltaFindingDocument(
                    section=name,
                    key=key,
                    label=str(shown.get("label") or key),
                    gene=shown.get("gene"),
                    changes=kinds,
                    before=sa,
                    after=sb,
                    confidence=str(shown.get("confidence") or "not_assessed"),
                    disclaimer=str(shown.get("disclaimer") or ""),
                    release_changes=related,
                )
            )
    return sections, changes


def _counts(items: Sequence[Any], field: str) -> Counter[str]:
    return Counter(str(i.get(field)) for i in items if isinstance(i, Mapping))


def _changes(
    before: Mapping[str, Any], after: Mapping[str, Any], report: bool
) -> list[DeltaChangeDocument]:
    changes: list[DeltaChangeDocument] = []

    def add(area: ChangeArea, key: str, a: object, b: object) -> None:
        if a != b:
            changes.append(DeltaChangeDocument(area=area, key=key, before=a, after=b))

    add("status", "status", before.get("status"), after.get("status"))
    add(
        "status",
        "error",
        (before.get("error") or {}).get("code")
        or (before.get("error") or {}).get("kind"),
        (after.get("error") or {}).get("code")
        or (after.get("error") or {}).get("kind"),
    )
    warned_a = _counts(before.get("warnings") or [], "code")
    warned_b = _counts(after.get("warnings") or [], "code")
    for code in sorted(warned_a.keys() | warned_b.keys()):
        add("warning", code, warned_a.get(code, 0), warned_b.get(code, 0))
    prov_a, prov_b = before.get("provenance") or {}, after.get("provenance") or {}
    add("version", "wgsextract", prov_a.get("version"), prov_b.get("version"))
    tools_a, tools_b = prov_a.get("tools") or {}, prov_b.get("tools") or {}
    for tool in sorted(tools_a.keys() | tools_b.keys()):
        # Older manifests saved a marker when a tool reported no version.
        add(
            "tool",
            tool,
            reported_tool_version(tools_a.get(tool)),
            reported_tool_version(tools_b.get(tool)),
        )
    ref_a, ref_b = prov_a.get("reference") or {}, prov_b.get("reference") or {}
    add("reference", "fingerprint", ref_a.get("fingerprint"), ref_b.get("fingerprint"))
    if report:
        # A report's metrics and documents restate its sections, which are compared.
        return changes
    metrics_a, metrics_b = before.get("metrics") or {}, after.get("metrics") or {}
    for metric in sorted(metrics_a.keys() | metrics_b.keys()):
        add("metric", metric, metrics_a.get(metric), metrics_b.get(metric))

    def outputs(document: Mapping[str, Any]) -> dict[str, object]:
        return {
            f"{r.get('role')}:{Path(str(r.get('path') or '')).name}": r.get(
                "fingerprint"
            )
            for r in document.get("outputs") or []
            if isinstance(r, Mapping)
        }

    out_a, out_b = outputs(before), outputs(after)
    for key in sorted(out_a.keys() | out_b.keys()):
        add("output", key, out_a.get(key), out_b.get(key))
    return changes


def compare(before_path: Path, after_path: Path) -> DeltaDocument:
    """The semantic delta from the run in ``before_path`` to ``after_path``."""
    documents = [load_manifest(p) for p in (before_path, after_path)]
    reports = [
        _report(d, p) for p, d in zip((before_path, after_path), documents, strict=True)
    ]
    (run_a, res_a), (run_b, res_b) = (
        _run(p, d, r)
        for p, d, r in zip((before_path, after_path), documents, reports, strict=True)
    )
    _check_compatible(run_a, run_b)
    releases = _releases(res_a, res_b)
    report_a, report_b = reports
    sections, section_changes = (
        _sections(report_a, report_b, releases) if report_a and report_b else ([], [])
    )
    changes = [
        *_changes(documents[0], documents[1], report_a is not None),
        *section_changes,
    ]
    findings = [f for s in sections for f in s["findings"]]
    added = sum("added" in f["changes"] for f in findings)
    removed = sum("removed" in f["changes"] for f in findings)
    not_compared = sum(not s["compared"] for s in sections)
    releases_changed = sum(r["change"] != "same" for r in releases)
    status_changed = any(c["area"] == "status" for c in changes)
    limitations = list(_LIMITATIONS if report_a else _LIMITATIONS[:1])
    if not (run_a["resources_recorded"] and run_b["resources_recorded"]):
        limitations.append(
            "A manifest written before releases were recorded leaves its "
            "resource releases unknown: no release comparison is made."
        )
    return DeltaDocument(
        schema=SCHEMA,
        before=run_a,
        after=run_b,
        summary=DeltaSummaryDocument(
            findings_added=added,
            findings_removed=removed,
            findings_changed=len(findings) - added - removed,
            findings_unchanged=sum(s["unchanged"] for s in sections),
            sections_not_compared=not_compared,
            releases_changed=releases_changed,
            resource_only=bool(releases_changed)
            and not findings
            and not status_changed
            and not any(c["area"] in ("metric", "output", "gene") for c in changes)
            and all(s["before_status"] == s["after_status"] for s in sections),
        ),
        releases=releases,
        sections=sections,
        changes=changes,
        disclaimer=NOT_DIAGNOSIS if report_a else None,
        limitations=limitations,
    )


def _state_text(state: DeltaFindingStateDocument | None) -> str:
    if state is None:
        return "-"
    parts = [state["value"]]
    if state["genotype"]:
        parts.append(state["genotype"])
    if state["stars"] is not None:
        parts.append(f"{state['stars']} stars")
    parts.append(state["confidence"])
    return ", ".join(parts)


def human_lines(delta: DeltaDocument) -> list[str]:
    """The delta as text for the terminal."""
    a, b = delta["before"], delta["after"]
    lines = [
        f"Delta of '{a['command']}' runs of {a['sample'] or b['sample'] or 'the sample'}: "
        f"{a['finished'] or a['manifest']} -> {b['finished'] or b['manifest']}"
    ]
    for r in delta["releases"]:
        build = f" ({r['build']})" if r["build"] else ""
        lines.append(
            f"  {r['name']}{build}: {r['before'] or 'unrecorded'} -> "
            f"{r['after'] or 'unrecorded'} ({r['change'].replace('_', ' ')})"
        )
    for s in delta["sections"]:
        if not s["compared"]:
            lines.append(f"  {s['title']}: {s['note']}")
            continue
        lines.append(
            f"  {s['title']}: {len(s['findings'])} changed, {s['unchanged']} unchanged"
        )
        if s["note"]:
            lines.append(f"    {s['note']}")
        for f in s["findings"]:
            related = (
                f"; release changed: {', '.join(f['release_changes'])}"
                if f["release_changes"]
                else ""
            )
            lines.append(
                f"    {', '.join(c.replace('_', ' ') for c in f['changes'])}: {f['label']} "
                f"[{_state_text(f['before'])} -> {_state_text(f['after'])}]{related}"
            )
    for c in delta["changes"]:
        lines.append(f"  {c['area']} {c['key']}: {c['before']} -> {c['after']}")
    summary = delta["summary"]
    if summary["resource_only"]:
        lines.append("  Only resources changed: no finding or run status changed.")
    elif not (delta["sections"] or delta["changes"] or delta["releases"]):
        lines.append("  No scientific change.")
    if delta["disclaimer"]:
        lines.append(delta["disclaimer"])
    return lines


def delta_schema() -> dict[str, object]:
    """The wgsextract.delta/1 JSON Schema, from the writer's types."""
    from wgsextract_cli.core.output_schema import Shape, output_schema

    return output_schema(
        DeltaDocument,
        shapes={
            DeltaDocument: Shape("delta", additional=False),
            DeltaRunDocument: Shape("run", additional=False),
            DeltaSummaryDocument: Shape("summary", additional=False),
            DeltaReleaseDocument: Shape("release", additional=False),
            DeltaSectionDocument: Shape("section", additional=False),
            DeltaFindingDocument: Shape("finding", additional=False),
            DeltaFindingStateDocument: Shape("findingState", additional=False),
            DeltaChangeDocument: Shape("change", additional=False),
        },
        schema_id="urn:wgsextract:schema:delta:1",
        title=SCHEMA,
        description="The semantic difference between two runs' result manifests "
        "(report diff's details). See docs/recheck-and-delta.md.",
    )
