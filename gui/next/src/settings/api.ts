export type Theme = "system" | "light" | "dark";
export type Mode = "automatic" | "full" | "low" | "off";
export type Network = {
  consent: "pending" | "accepted" | "deferred";
  mode: Mode;
  detectedCost: "constrained" | "unconstrained" | "unknown";
  allowUpdateChecks: boolean;
};
export type DesktopSettings = {
  path: string;
  target: string;
  values: { output_directory: string; temp_directory: string; keep_awake: boolean };
  workspace: string;
  bundleWorkspace: string;
  setup: string;
  setupSizeGB?: number;
  setupRevision: number;
  workspaceRevision?: string;
  appVersion?: string;
  ui: "classic" | "next";
  colorTheme?: Theme;
  network: Network;
};

export function desktopToken() {
  return (window as Window & { __GFC_API_TOKEN__?: string }).__GFC_API_TOKEN__
    ?? document.querySelector<HTMLMetaElement>('meta[name="gfc-api-token"]')?.content ?? "";
}

function headers(revision?: string) {
  return {
    "content-type": "application/json",
    "x-gfc-token": desktopToken(),
    ...(revision !== undefined ? { "x-wgse-workspace-revision": revision } : {}),
  };
}

async function post(path: string, body: object, signal?: AbortSignal, revision?: string) {
  const response = await fetch(`/api/${path}`, {
    method: "POST", redirect: "error", headers: headers(revision), body: JSON.stringify(body), signal,
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response;
}

export async function desktop<T>(path: string, body: object = {}, signal?: AbortSignal, revision?: string): Promise<T> {
  return (await post(path, body, signal, revision)).json() as Promise<T>;
}

type SetupEvent = { type: "step-start"; step: { label?: string } } |
  { type: "complete"; result: { status: string } };

export async function runSetup(settings: DesktopSettings, step: (label: string) => void, signal: AbortSignal) {
  const response = await post("next/setup/stream", { setupRevision: settings.setupRevision, allowLargeDownload: true },
    signal, settings.workspaceRevision);
  if (!response.body) throw new Error("Missing setup status");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  let status: string | undefined;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line) as SetupEvent;
        if (event.type === "step-start" && event.step.label) step(event.step.label);
        if (event.type === "complete") status = event.result.status;
      }
    }
  } finally {
    reader.releaseLock();
  }
  if (status !== "ok" && status !== "warning") throw new Error("Setup did not finish");
}
