import { desktopJson, desktopRequest } from "../desktop-api.ts";
import { bytes } from "../jobs/format.ts";
import type { GenomeFile, Person } from "../library.ts";
import { message } from "../locale.ts";
import { buildName, fileDepth, fileIssue } from "../routes/library/model.ts";
import { text } from "../strings.ts";
import { localPath } from "../guided/operations.ts";
import { sourcePath } from "../tools/context.ts";

export interface LibrarySourceChoice {
  person?: Person;
  file: GenomeFile;
  path: string;
}

type PickerRow = Pick<LibrarySourceChoice, "person" | "file">;

export interface EvaluatedLibraryFile {
  file: GenomeFile;
  path?: string;
  selectable: boolean;
  reason?: string;
  issue?: string;
  selected: boolean;
}

export interface LibrarySourceGroup {
  id: string;
  person?: Person;
  label: string;
  files: EvaluatedLibraryFile[];
  selectableCount: number;
  totalCount: number;
  selected: boolean;
}

export interface LibrarySourceCatalogView {
  groups: LibrarySourceGroup[];
  selectableCount: number;
  unavailableCount: number;
  totalFiles: number;
  showingUnavailable: boolean;
}

export interface BuildLibrarySourceGroupsInput {
  people: readonly Person[];
  unassigned?: readonly GenomeFile[];
  accepts: (file: GenomeFile) => boolean;
  allowNeedsFix?: boolean;
  selectedPersonId?: string;
  selectedPath?: string;
  caseMatch?: PickerRow;
  query?: string;
  showUnavailable?: boolean;
}

function buildSearchAliases(build: string | null | undefined, ref: string | null | undefined): string[] {
  const tokens: string[] = [];
  if (build) tokens.push(build);
  const normalized = buildName(build);
  if (normalized && normalized !== build) tokens.push(normalized);
  if (ref) tokens.push(ref);
  const key = build?.trim().toLowerCase() ?? "";
  if (key === "hg38" || key === "b38" || key === "grch38") tokens.push("hg38", "grch38", "b38");
  else if (key === "hg19" || key === "hg37" || key === "b37" || key === "grch37") tokens.push("hg19", "grch37", "b37");
  else if (key === "t2t" || key.includes("chm13")) tokens.push("t2t", "chm13");
  return tokens;
}

export function fileSearchText(file: GenomeFile, groupLabel: string, person?: Person): string {
  return [
    groupLabel,
    person?.relationship,
    person?.note,
    file.name,
    file.tag,
    ...buildSearchAliases(file.build, file.ref),
  ]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
}

export function matchesSearchTokens(haystack: string, tokens: readonly string[]): boolean {
  return tokens.every((token) => haystack.includes(token));
}

export function evaluateLibraryFile(
  file: GenomeFile,
  options: {
    accepts: (file: GenomeFile) => boolean;
    allowNeedsFix?: boolean;
    selected?: boolean;
  }
): EvaluatedLibraryFile {
  const path = sourcePath(file)?.trim() || undefined;
  const issue = fileIssue(file);
  const selected = options.selected ?? false;

  if (file.status === "being_made") {
    return { file, path, selectable: false, reason: text.beingMade, issue, selected };
  }
  if (file.status === "online_only") {
    return { file, path, selectable: false, reason: text.onlineOnly, issue, selected };
  }
  if (file.status === "needs_fix" && !options.allowNeedsFix) {
    return { file, path, selectable: false, reason: issue ?? text.needsFix, issue, selected };
  }
  if (!path || !localPath(path)) {
    return {
      file,
      path,
      selectable: false,
      reason: message("next.ui.components.librarySourcePicker.no-local-path"),
      issue,
      selected,
    };
  }
  if (!options.accepts(file)) {
    return {
      file,
      path,
      selectable: false,
      reason: message("next.ui.components.librarySourcePicker.not-compatible"),
      issue,
      selected,
    };
  }
  return { file, path, selectable: true, issue, selected };
}

export function fileDisplayFacts(file: GenomeFile): string[] {
  const build = buildName(file.build);
  const mean = fileDepth(file);
  return [
    build && file.ref && file.ref !== build ? `${build} (${file.ref})` : build || file.ref,
    mean ? message("next.coverage.sourceMean", { depth: mean }) : undefined,
    file.size_gb > 0 ? bytes(file.size_gb * 1e9) : undefined,
  ].filter((value): value is string => Boolean(value));
}

export function findLibrarySourceByPath(
  people: readonly Person[],
  unassigned: readonly GenomeFile[],
  path: string
): LibrarySourceChoice | undefined {
  const trimmed = path.trim();
  if (!trimmed) return undefined;
  for (const person of people) {
    const file = person.files.find((entry) => sourcePath(entry)?.trim() === trimmed);
    if (file) return { person, file, path: trimmed };
  }
  const orphan = unassigned.find((entry) => sourcePath(entry)?.trim() === trimmed);
  if (orphan) return { file: orphan, path: trimmed };
  return undefined;
}

const drivePath = /^[a-z]:[/\\](?![/\\])/i;

function sameWindowsPathSeparators(left: string, right: string): boolean {
  return drivePath.test(left) && drivePath.test(right) && left.replaceAll("\\", "/") === right.replaceAll("\\", "/");
}

// Only the picker tick may use an alias; summary and inference lookups stay exact.
function pickerRows(
  people: readonly Person[],
  unassigned: readonly GenomeFile[],
  selectedPersonId?: string
): PickerRow[] {
  return [
    ...people
      .filter((person) => !selectedPersonId || person.id === selectedPersonId)
      .flatMap((person) => person.files.map((file) => ({ person, file }))),
    ...(!selectedPersonId ? unassigned.map((file) => ({ file })) : []),
  ];
}

function pickerAlias(choices: PickerRow[], path: string, caseMatch?: PickerRow): PickerRow | undefined {
  if (choices.some(({ file }) => sourcePath(file)?.trim() === path)) return undefined;
  const aliases = choices.filter(({ file }) => sameWindowsPathSeparators(sourcePath(file)?.trim() ?? "", path));
  if (aliases.length) return aliases.length === 1 ? aliases[0] : undefined;
  return caseMatch;
}

export function pickerCaseRequest(
  people: readonly Person[],
  unassigned: readonly GenomeFile[],
  selectedPath: string | undefined,
  selectedPersonId: string | undefined,
  scope: string | undefined,
  revision: string | undefined
) {
  const path = selectedPath?.trim();
  if (!scope || !path || !drivePath.test(path)) return;
  const rows = pickerRows(people, unassigned, selectedPersonId);
  if (!rows.length || rows.some(({ file }) => sameWindowsPathSeparators(sourcePath(file)?.trim() ?? "", path))) return;
  return { rows, revision, body: { scope, path, person_id: selectedPersonId ?? "" } };
}

export async function resolvePickerCaseMatch(
  request: NonNullable<ReturnType<typeof pickerCaseRequest>>,
  signal: AbortSignal
): Promise<PickerRow | undefined> {
  try {
    const response = await desktopRequest("/api/next/library/picker-match", {
      method: "POST",
      json: request.body,
      signal,
      headers: request.revision ? { "X-WGSE-Workspace-Revision": request.revision } : {},
    });
    const match = await desktopJson<{ file_id?: string; person_id?: string }>(response);
    if (signal.aborted || !match.file_id) return;
    const rows = request.rows.filter(
      ({ person, file }) => file.id === match.file_id && (person?.id ?? "") === match.person_id
    );
    return rows.length === 1 ? rows[0] : undefined;
  } catch {
    // An unavailable or outdated display match never changes manual input.
    return undefined;
  }
}

export function buildLibrarySourceGroups({
  people,
  unassigned = [],
  accepts,
  allowNeedsFix = false,
  selectedPersonId,
  selectedPath,
  caseMatch,
  query = "",
  showUnavailable = false,
}: BuildLibrarySourceGroupsInput): LibrarySourceCatalogView {
  const tokens = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const hasQuery = tokens.length > 0;
  const unassignedLabel = message("next.ui.components.librarySourcePicker.unassigned");
  const currentPath = selectedPath?.trim() ?? "";
  const alias = drivePath.test(currentPath)
    ? pickerAlias(pickerRows(people, unassigned, selectedPersonId), currentPath, caseMatch)
    : undefined;
  const isSelected = (file: GenomeFile, person?: Person) =>
    Boolean(
      currentPath &&
      (!selectedPersonId || person?.id === selectedPersonId) &&
      (sourcePath(file)?.trim() === currentPath || (alias?.file === file && alias.person === person))
    );

  const orderedPeople = selectedPersonId
    ? [
        ...people.filter((person) => person.id === selectedPersonId),
        ...people.filter((person) => person.id !== selectedPersonId),
      ]
    : [...people];

  interface RawGroup {
    id: string;
    person?: Person;
    label: string;
    selected: boolean;
    evaluated: EvaluatedLibraryFile[];
    groupMatchesQuery: boolean;
  }

  const rawGroups: RawGroup[] = [];
  let totalSelectable = 0;
  let totalUnavailable = 0;
  let totalFiles = 0;

  for (const person of orderedPeople) {
    const groupSelected = Boolean(selectedPersonId && person.id === selectedPersonId);
    const groupSearch = [person.name, person.relationship, person.note].filter(Boolean).join(" ").toLowerCase();
    const evaluated = person.files
      .map((file) => evaluateLibraryFile(file, { accepts, allowNeedsFix, selected: isSelected(file, person) }))
      .sort(
        (a, b) => Number(b.selectable) - Number(a.selectable) || Number(Boolean(a.issue)) - Number(Boolean(b.issue))
      );

    totalFiles += evaluated.length;
    for (const entry of evaluated) {
      if (entry.selectable) totalSelectable += 1;
      else totalUnavailable += 1;
    }

    const matching = hasQuery
      ? evaluated.filter((entry) => matchesSearchTokens(fileSearchText(entry.file, person.name, person), tokens))
      : evaluated;
    const groupMatchesQuery = hasQuery && matchesSearchTokens(groupSearch, tokens);
    rawGroups.push({
      id: `person:${person.id}`,
      person,
      label: person.name,
      selected: groupSelected || matching.some((entry) => entry.selected),
      evaluated: matching,
      groupMatchesQuery,
    });
  }

  if (unassigned.length > 0) {
    const evaluated = unassigned
      .map((file) => evaluateLibraryFile(file, { accepts, allowNeedsFix, selected: isSelected(file) }))
      .sort(
        (a, b) => Number(b.selectable) - Number(a.selectable) || Number(Boolean(a.issue)) - Number(Boolean(b.issue))
      );

    totalFiles += evaluated.length;
    for (const entry of evaluated) {
      if (entry.selectable) totalSelectable += 1;
      else totalUnavailable += 1;
    }

    const matching = hasQuery
      ? evaluated.filter((entry) => matchesSearchTokens(fileSearchText(entry.file, unassignedLabel), tokens))
      : evaluated;
    rawGroups.push({
      id: "unassigned",
      label: unassignedLabel,
      selected: !selectedPersonId && matching.some((entry) => entry.selected),
      evaluated: matching,
      groupMatchesQuery: hasQuery && matchesSearchTokens(unassignedLabel.toLowerCase(), tokens),
    });
  }

  const matchedSelectableTotal = rawGroups.reduce(
    (sum, raw) => sum + raw.evaluated.filter((entry) => entry.selectable).length,
    0
  );
  const autoShowUnavailable =
    (totalSelectable === 0 && totalUnavailable > 0) || (hasQuery && matchedSelectableTotal === 0);
  const showingUnavailable = showUnavailable || autoShowUnavailable;

  const groups: LibrarySourceGroup[] = [];
  for (const raw of rawGroups) {
    const selectable = raw.evaluated.filter((entry) => entry.selectable);
    // When searching for a person by name who only has unavailable files, surface why instead of hiding them.
    const revealGroupUnavailable = showingUnavailable || (hasQuery && selectable.length === 0 && raw.groupMatchesQuery);
    const visibleFiles = revealGroupUnavailable ? raw.evaluated : selectable;
    if (visibleFiles.length === 0 && !(revealGroupUnavailable && raw.person && raw.groupMatchesQuery)) continue;
    groups.push({
      id: raw.id,
      person: raw.person,
      label: raw.label,
      files: visibleFiles,
      selectableCount: selectable.length,
      totalCount: raw.evaluated.length,
      selected: raw.selected,
    });
  }

  return {
    groups,
    selectableCount: totalSelectable,
    unavailableCount: totalUnavailable,
    totalFiles,
    showingUnavailable,
  };
}
