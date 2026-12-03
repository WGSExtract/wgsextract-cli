export interface GenomeFile {
  id: string;
  name: string;
  path?: string;
  tag: string;
  build?: string | null;
  ref?: string | null;
  depth?: number | null;
  size_gb: number;
  status: "ready" | "needs_fix" | "being_made";
  job?: string;
}

export interface Person {
  id: string;
  name: string;
  note?: string;
  removed?: boolean;
  files: GenomeFile[];
}

export interface Library {
  people: Person[];
  unassigned: GenomeFile[];
}

export interface Disk {
  id: string;
  name: string;
  free_gb: number;
}

type RealFile = Omit<GenomeFile, "tag" | "size_gb"> & { kind: string; size_bytes: number; sex?: string };
type WireFile = GenomeFile | RealFile;
type WireLibrary = { people: (Omit<Person, "files"> & { files: WireFile[] })[]; unassigned: WireFile[] };
type WireDisk = Disk | (Omit<Disk, "free_gb"> & { free_bytes: number });

function displayFile(file: WireFile): GenomeFile {
  return "kind" in file ? { ...file, tag: file.kind, size_gb: file.size_bytes / 1e9 } : file;
}

async function json<T>(path: string, signal: AbortSignal): Promise<T> {
  const response = await fetch(path, { redirect: "error", signal });
  if (!response.ok) throw new Error(`Library request returned ${response.status}`);
  return response.json();
}

export async function readLibrary(signal: AbortSignal) {
  const [library, inventory] = await Promise.all([
    json<WireLibrary>("/v1/library", signal),
    json<{ disks: WireDisk[] }>("/v1/disks", signal),
  ]);
  return {
    people: library.people.filter((person) => !person.removed)
      .map((person) => ({ ...person, files: person.files.map(displayFile) })),
    unassigned: library.unassigned.map(displayFile),
    disks: inventory.disks.map((disk) => "free_bytes" in disk ? { ...disk, free_gb: disk.free_bytes / 1e9 } : disk),
  } satisfies Library & { disks: Disk[] };
}

export interface JobUpdate {
  stage?: string;
  fraction?: number;
}

export type TerminalJobStatus = "succeeded" | "failed" | "cancelled" | "interrupted";

export function readProgress(data: string): JobUpdate {
  const value: unknown = JSON.parse(data);
  if (!value || typeof value !== "object") return {};
  const fraction = "fraction" in value ? value.fraction : null;
  const stage = "stage" in value && typeof value.stage === "string" ? value.stage : undefined;
  return {
    stage,
    fraction: typeof fraction === "number" && Number.isFinite(fraction) && fraction >= 0 && fraction <= 1
      ? fraction : undefined,
  };
}

export function watchJob(id: string, update: (progress: JobUpdate) => void, finished: (status: TerminalJobStatus) => void) {
  const source = new EventSource(`/v1/jobs/${encodeURIComponent(id)}/events`);
  source.addEventListener("progress", (event: MessageEvent<string>) => {
    try { update(readProgress(event.data)); } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
    }
  });
  source.addEventListener("status", (event: MessageEvent<string>) => {
    try {
      const { status } = JSON.parse(event.data);
      if (status === "succeeded" || status === "failed" || status === "cancelled" || status === "interrupted") {
        source.close();
        finished(status);
      }
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
    }
  });
  source.addEventListener("error", () => update({}));
  return () => source.close();
}

export function initials(name: string) {
  return name.trim().split(/\s+/).slice(0, 2).map((part) => Array.from(part)[0] ?? "").join("").toLocaleUpperCase();
}

export function diskSize(gb: number) {
  const [size, unit] = gb >= 1000 ? [gb / 1000, "TB"] : gb >= 1 ? [gb, "GB"] : [gb * 1000, "MB"];
  return new Intl.NumberFormat(undefined, { style: "unit", unit: { TB: "terabyte", GB: "gigabyte", MB: "megabyte" }[unit], maximumFractionDigits: 1 }).format(size);
}
